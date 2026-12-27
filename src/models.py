from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Tuple


@dataclass(frozen=True)
class FundConfig:
    fund_id: str
    name: str
    legal_name: str
    cik: str
    group_id: str
    group_name: str
    fallback_ciks: Tuple[str, ...] = ()

    @property
    def normalized_cik(self) -> str:
        return self.cik.strip().zfill(10)

    @property
    def all_ciks(self) -> Tuple[str, ...]:
        seen: List[str] = []
        for raw in (self.cik, *self.fallback_ciks):
            norm = raw.strip().zfill(10)
            if norm not in seen:
                seen.append(norm)
        return tuple(seen)


@dataclass(frozen=True)
class FilingRecord:
    cik: str
    accession_number: str
    form: str
    filing_date: str
    report_date: str
    primary_document: str = ""

    @property
    def is_amendment(self) -> bool:
        return self.form.upper().endswith("/A")

    @property
    def accession_no_nodash(self) -> str:
        return self.accession_number.replace("-", "")

    @property
    def cik_int_str(self) -> str:
        return str(int(self.cik))


@dataclass(frozen=True)
class RawHolding:
    cusip: str
    name_of_issuer: str
    title_of_class: str
    value: int
    shares: int
    share_type: str = "SH"
    put_call: Optional[str] = None
    investment_discretion: str = ""
    other_manager: str = ""


@dataclass
class Holding:
    cusip: str
    name_of_issuer: str
    title_of_class: str
    value: int
    shares: int
    share_type: str = "SH"
    put_call: Optional[str] = None
    row_count: int = 1

    @property
    def position_key(self) -> str:
        if self.put_call:
            return f"{self.cusip}:{self.put_call.upper()}"
        return self.cusip


@dataclass
class QuarterPortfolio:
    fund: FundConfig
    report_date: str
    filing_dates: List[str]
    accession_numbers: List[str]
    forms: List[str]
    holdings: Dict[str, Holding]
    total_value: int
    excluded_option_rows: int = 0
    amendment_applied: bool = False
    amendment_types: List[str] = field(default_factory=list)


@dataclass(frozen=True)
class TickerResolution:
    cusip: str
    ticker: str
    source: str  # "openfigi" | "cache" | "fallback_issuer"
    mapped_name: Optional[str] = None
    exch_code: Optional[str] = None
    security_type: Optional[str] = None


@dataclass
class PositionChange:
    position_key: str
    cusip: str
    ticker: str
    ticker_source: str
    name_of_issuer: str
    put_call: Optional[str]
    status: str  # "NEW" | "EXIT" | "ADD" | "REDUCE" | "HOLD"
    prev_shares: int
    curr_shares: int
    share_change: int
    share_change_pct: Optional[float]
    prev_value: int
    curr_value: int
    value_change: int
    prev_weight_pct: float
    current_weight_pct: float
    weight_change_pp: float
    rank: Optional[int]
    row_count: int = 1

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class FundAnalysis:
    fund_id: str
    fund_name: str
    legal_name: str
    cik: str
    group_id: str
    group_name: str
    current_report_date: str
    previous_report_date: str
    current_filing_dates: List[str]
    previous_filing_dates: List[str]
    current_forms: List[str]
    previous_forms: List[str]
    current_total_value: int
    previous_total_value: int
    excluded_option_rows_current: int
    excluded_option_rows_previous: int
    amendment_applied_current: bool
    amendment_applied_previous: bool
    summary_counts: Dict[str, int]
    positions: List[PositionChange]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "fund_id": self.fund_id,
            "fund_name": self.fund_name,
            "legal_name": self.legal_name,
            "cik": self.cik,
            "group_id": self.group_id,
            "group_name": self.group_name,
            "current_report_date": self.current_report_date,
            "previous_report_date": self.previous_report_date,
            "current_filing_dates": self.current_filing_dates,
            "previous_filing_dates": self.previous_filing_dates,
            "current_forms": self.current_forms,
            "previous_forms": self.previous_forms,
            "current_total_value": self.current_total_value,
            "previous_total_value": self.previous_total_value,
            "excluded_option_rows_current": self.excluded_option_rows_current,
            "excluded_option_rows_previous": self.excluded_option_rows_previous,
            "amendment_applied_current": self.amendment_applied_current,
            "amendment_applied_previous": self.amendment_applied_previous,
            "summary_counts": self.summary_counts,
            "positions": [p.to_dict() for p in self.positions],
        }


@dataclass
class ConsensusHolderDetail:
    fund_id: str
    fund_name: str
    group_id: str
    group_name: str
    status: str
    curr_shares: int
    curr_value: int
    current_weight_pct: float
    weight_change_pp: float
    share_change_pct: Optional[float]
    rank: Optional[int]
    is_bullish_signal: bool

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class ConsensusHolding:
    position_key: str
    cusip: str
    ticker: str
    ticker_source: str
    name_of_issuer: str
    put_call: Optional[str]
    holder_count: int
    new_count: int
    add_10pct_plus_count: int
    bullish_fund_count: int
    add_count: int
    reduce_count: int
    hold_count: int
    total_value: int
    avg_weight_pct: float
    holders: List[ConsensusHolderDetail]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "position_key": self.position_key,
            "cusip": self.cusip,
            "ticker": self.ticker,
            "ticker_source": self.ticker_source,
            "name_of_issuer": self.name_of_issuer,
            "put_call": self.put_call,
            "holder_count": self.holder_count,
            "new_count": self.new_count,
            "add_10pct_plus_count": self.add_10pct_plus_count,
            "bullish_fund_count": self.bullish_fund_count,
            "add_count": self.add_count,
            "reduce_count": self.reduce_count,
            "hold_count": self.hold_count,
            "total_value": self.total_value,
            "avg_weight_pct": self.avg_weight_pct,
            "holders": [h.to_dict() for h in self.holders],
        }
