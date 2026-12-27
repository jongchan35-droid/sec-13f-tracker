from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .models import (
    ConsensusHolderDetail,
    ConsensusHolding,
    FundAnalysis,
    PositionChange,
    QuarterPortfolio,
    TickerResolution,
)


def classify_position_status(prev_shares: int, curr_shares: int) -> str:
    if prev_shares == 0 and curr_shares > 0:
        return "NEW"
    if prev_shares > 0 and curr_shares == 0:
        return "EXIT"
    if curr_shares > prev_shares:
        return "ADD"
    if curr_shares < prev_shares:
        return "REDUCE"
    return "HOLD"


def analyze_fund(
    previous: QuarterPortfolio,
    current: QuarterPortfolio,
    ticker_map: Mapping[str, TickerResolution],
) -> FundAnalysis:
    """Compare previous and current quarter portfolios for a single fund."""
    all_keys = set(previous.holdings.keys()) | set(current.holdings.keys())
    prev_total = previous.total_value
    curr_total = current.total_value

    raw_positions: List[PositionChange] = []
    for key in all_keys:
        prev_h = previous.holdings.get(key)
        curr_h = current.holdings.get(key)

        ref = curr_h or prev_h
        assert ref is not None

        prev_shares = prev_h.shares if prev_h else 0
        curr_shares = curr_h.shares if curr_h else 0
        prev_value = prev_h.value if prev_h else 0
        curr_value = curr_h.value if curr_h else 0

        status = classify_position_status(prev_shares, curr_shares)
        share_change = curr_shares - prev_shares
        value_change = curr_value - prev_value

        if status == "NEW":
            share_change_pct: Optional[float] = None
        elif status == "EXIT":
            share_change_pct = -100.0
        elif prev_shares > 0:
            share_change_pct = round((share_change / prev_shares) * 100.0, 2)
        else:
            share_change_pct = None

        prev_weight_pct = round((prev_value / prev_total) * 100.0, 4) if (prev_total > 0 and prev_value > 0) else 0.0
        current_weight_pct = round((curr_value / curr_total) * 100.0, 4) if (curr_total > 0 and curr_value > 0) else 0.0
        weight_change_pp = round(current_weight_pct - prev_weight_pct, 4)

        resolution = ticker_map.get(ref.cusip)
        if resolution is not None:
            ticker = resolution.ticker
            ticker_source = resolution.source
        else:
            ticker = ref.name_of_issuer or ref.cusip
            ticker_source = "fallback_issuer"

        raw_positions.append(
            PositionChange(
                position_key=key,
                cusip=ref.cusip,
                ticker=ticker,
                ticker_source=ticker_source,
                name_of_issuer=ref.name_of_issuer,
                put_call=ref.put_call,
                status=status,
                prev_shares=prev_shares,
                curr_shares=curr_shares,
                share_change=share_change,
                share_change_pct=share_change_pct,
                prev_value=prev_value,
                curr_value=curr_value,
                value_change=value_change,
                prev_weight_pct=prev_weight_pct,
                current_weight_pct=current_weight_pct,
                weight_change_pp=weight_change_pp,
                rank=None,
                row_count=curr_h.row_count if curr_h else 0,
            )
        )

    active = [p for p in raw_positions if p.status != "EXIT"]
    exited = [p for p in raw_positions if p.status == "EXIT"]

    active.sort(key=lambda p: (-p.curr_value, -p.curr_shares, p.position_key))
    for idx, pos in enumerate(active, start=1):
        pos.rank = idx

    exited.sort(key=lambda p: (-p.prev_value, -p.prev_shares, p.position_key))
    ordered_positions = active + exited

    summary_counts = {
        "NEW": sum(1 for p in ordered_positions if p.status == "NEW"),
        "ADD": sum(1 for p in ordered_positions if p.status == "ADD"),
        "REDUCE": sum(1 for p in ordered_positions if p.status == "REDUCE"),
        "HOLD": sum(1 for p in ordered_positions if p.status == "HOLD"),
        "EXIT": sum(1 for p in ordered_positions if p.status == "EXIT"),
        "total_active_positions": len(active),
    }

    fund = current.fund
    return FundAnalysis(
        fund_id=fund.fund_id,
        fund_name=fund.name,
        legal_name=fund.legal_name,
        cik=fund.normalized_cik,
        group_id=fund.group_id,
        group_name=fund.group_name,
        current_report_date=current.report_date,
        previous_report_date=previous.report_date,
        current_filing_dates=current.filing_dates,
        previous_filing_dates=previous.filing_dates,
        current_forms=current.forms,
        previous_forms=previous.forms,
        current_total_value=curr_total,
        previous_total_value=prev_total,
        excluded_option_rows_current=current.excluded_option_rows,
        excluded_option_rows_previous=previous.excluded_option_rows,
        amendment_applied_current=current.amendment_applied,
        amendment_applied_previous=previous.amendment_applied,
        summary_counts=summary_counts,
        positions=ordered_positions,
    )


def analyze_consensus(
    fund_analyses: Sequence[FundAnalysis],
    min_holders: int = 2,
    add_threshold_pct: float = 10.0,
) -> List[ConsensusHolding]:
    """Aggregate holdings owned simultaneously by at least `min_holders` funds.

    Sorted primarily by `bullish_fund_count` (funds with NEW entry or >=10% share ADD),
    then by `holder_count`, then by `total_value`.
    """
    grouped: Dict[str, List[Tuple[FundAnalysis, PositionChange]]] = defaultdict(list)

    for analysis in fund_analyses:
        for pos in analysis.positions:
            if pos.status == "EXIT" or pos.curr_shares <= 0:
                continue
            grouped[pos.position_key].append((analysis, pos))

    consensus_items: List[ConsensusHolding] = []
    for position_key, entries in grouped.items():
        if len(entries) < min_holders:
            continue

        sample_pos = entries[0][1]
        new_count = 0
        add_10pct_plus_count = 0
        add_count = 0
        reduce_count = 0
        hold_count = 0
        total_value = 0
        weight_sum = 0.0
        holders: List[ConsensusHolderDetail] = []

        for analysis, pos in entries:
            is_new = pos.status == "NEW"
            is_add_10pct_plus = (
                pos.status == "ADD"
                and pos.share_change_pct is not None
                and pos.share_change_pct >= add_threshold_pct
            )
            is_bullish = is_new or is_add_10pct_plus

            if is_new:
                new_count += 1
            elif pos.status == "ADD":
                add_count += 1
                if is_add_10pct_plus:
                    add_10pct_plus_count += 1
            elif pos.status == "REDUCE":
                reduce_count += 1
            elif pos.status == "HOLD":
                hold_count += 1

            total_value += pos.curr_value
            weight_sum += pos.current_weight_pct

            holders.append(
                ConsensusHolderDetail(
                    fund_id=analysis.fund_id,
                    fund_name=analysis.fund_name,
                    group_id=analysis.group_id,
                    group_name=analysis.group_name,
                    status=pos.status,
                    curr_shares=pos.curr_shares,
                    curr_value=pos.curr_value,
                    current_weight_pct=pos.current_weight_pct,
                    weight_change_pp=pos.weight_change_pp,
                    share_change_pct=pos.share_change_pct,
                    rank=pos.rank,
                    is_bullish_signal=is_bullish,
                )
            )

        holders.sort(key=lambda h: (not h.is_bullish_signal, -h.current_weight_pct, h.fund_name))
        bullish_fund_count = new_count + add_10pct_plus_count
        avg_weight_pct = round(weight_sum / len(entries), 4)

        consensus_items.append(
            ConsensusHolding(
                position_key=position_key,
                cusip=sample_pos.cusip,
                ticker=sample_pos.ticker,
                ticker_source=sample_pos.ticker_source,
                name_of_issuer=sample_pos.name_of_issuer,
                put_call=sample_pos.put_call,
                holder_count=len(entries),
                new_count=new_count,
                add_10pct_plus_count=add_10pct_plus_count,
                bullish_fund_count=bullish_fund_count,
                add_count=add_count,
                reduce_count=reduce_count,
                hold_count=hold_count,
                total_value=total_value,
                avg_weight_pct=avg_weight_pct,
                holders=holders,
            )
        )

    consensus_items.sort(
        key=lambda item: (
            -item.bullish_fund_count,
            -item.holder_count,
            -item.total_value,
            item.position_key,
        )
    )
    return consensus_items


def build_full_report(
    fund_analyses: Sequence[FundAnalysis],
    groups_meta: Sequence[Mapping[str, str]],
    include_options: bool = False,
    min_holders: int = 2,
    add_threshold_pct: float = 10.0,
    errors: Optional[List[Dict[str, str]]] = None,
) -> Dict[str, Any]:
    """Assemble the complete JSON-serializable 13F analysis report."""
    overall_consensus = analyze_consensus(
        fund_analyses,
        min_holders=min_holders,
        add_threshold_pct=add_threshold_pct,
    )

    by_group: Dict[str, Any] = {}
    for group in groups_meta:
        gid = group["id"]
        gname = group["name"]
        group_analyses = [fa for fa in fund_analyses if fa.group_id == gid]
        group_consensus = analyze_consensus(
            group_analyses,
            min_holders=min_holders,
            add_threshold_pct=add_threshold_pct,
        )
        by_group[gid] = {
            "group_id": gid,
            "group_name": gname,
            "analyzed_fund_count": len(group_analyses),
            "funds": [fa.fund_name for fa in group_analyses],
            "consensus_count": len(group_consensus),
            "consensus_holdings": [c.to_dict() for c in group_consensus],
        }

    return {
        "metadata": {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "include_options": include_options,
            "consensus_min_holders": min_holders,
            "bullish_add_threshold_pct": add_threshold_pct,
            "total_funds_analyzed": len(fund_analyses),
            "error_count": len(errors or []),
        },
        "errors": errors or [],
        "consensus": {
            "overall_count": len(overall_consensus),
            "overall": [c.to_dict() for c in overall_consensus],
            "by_group": by_group,
        },
        "funds": {fa.fund_id: fa.to_dict() for fa in fund_analyses},
    }
