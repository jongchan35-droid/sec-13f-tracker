from __future__ import annotations

import json
from pathlib import Path
from typing import Dict
from unittest.mock import MagicMock

import pytest

from src.analyzer import analyze_consensus, analyze_fund, build_full_report
from src.edgar_fetcher import (
    aggregate_holdings,
    build_quarter_portfolio,
    parse_amendment_metadata,
    parse_infotable_xml,
    select_recent_quarter_filings,
)
from src.models import FilingRecord, FundConfig, TickerResolution
from src.ticker_mapper import OpenFIGITickerMapper, select_best_figi_record

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


def _load_fixture(name: str) -> str:
    return (FIXTURES_DIR / name).read_text(encoding="utf-8")


def _sample_ticker_map() -> Dict[str, TickerResolution]:
    mapping = {
        "037833100": "AAPL",
        "594918104": "MSFT",
        "67066G104": "NVDA",
        "458140100": "INTC",
        "023135106": "AMZN",
        "02079K305": "GOOGL",
        "78462F103": "SPY",
        "30303M102": "META",
    }
    return {
        cusip: TickerResolution(cusip=cusip, ticker=ticker, source="cache")
        for cusip, ticker in mapping.items()
    }


def _make_fund(fund_id: str, name: str, cik: str, group_id: str, group_name: str) -> FundConfig:
    return FundConfig(
        fund_id=fund_id,
        name=name,
        legal_name=name,
        cik=cik,
        group_id=group_id,
        group_name=group_name,
    )


def test_parse_infotable_xml_and_cusip_aggregation() -> None:
    raw_q1 = parse_infotable_xml(_load_fixture("fund_a_q1_infotable.xml"))
    assert len(raw_q1) == 6

    # Default: exclude options (SPY Put) and aggregate split AAPL rows
    holdings, excluded = aggregate_holdings(raw_q1, include_options=False)
    assert excluded == 1
    assert "78462F103" not in holdings
    assert "78462F103:PUT" not in holdings

    aapl = holdings["037833100"]
    assert aapl.shares == 1500
    assert aapl.value == 300000
    assert aapl.row_count == 2

    # With include_options=True: option row is preserved with put_call metadata
    holdings_with_opt, excluded_with_opt = aggregate_holdings(raw_q1, include_options=True)
    assert excluded_with_opt == 0
    assert "78462F103:PUT" in holdings_with_opt
    assert holdings_with_opt["78462F103:PUT"].put_call == "PUT"
    assert holdings_with_opt["78462F103:PUT"].value == 500000


def test_amendment_handling_restatement_and_new_holdings() -> None:
    fund_a = _make_fund("fund_a", "Fund A", "0001000001", "group_1", "초장기 혁신 성장")
    orig_filing = FilingRecord("0001000001", "0001000001-26-000010", "13F-HR", "2026-08-14", "2026-06-30")
    amend_filing = FilingRecord("0001000001", "0001000001-26-000020", "13F-HR/A", "2026-09-01", "2026-06-30")

    q2_rows = parse_infotable_xml(_load_fixture("fund_a_q2_infotable.xml"))
    amend_rows = parse_infotable_xml(_load_fixture("fund_a_q2_amendment.xml"))

    # Case 1: NEW HOLDINGS appends GOOGL to original Q2 rows
    portfolio_new_holdings = build_quarter_portfolio(
        fund=fund_a,
        report_date="2026-06-30",
        filing_batches=[
            (orig_filing, None, q2_rows),
            (amend_filing, "NEW HOLDINGS", amend_rows),
        ],
        include_options=False,
    )
    assert portfolio_new_holdings.amendment_applied is True
    assert "02079K305" in portfolio_new_holdings.holdings
    assert "037833100" in portfolio_new_holdings.holdings
    assert portfolio_new_holdings.total_value == 1_050_000

    # Case 2: RESTATEMENT replaces original Q2 rows with amendment rows
    portfolio_restatement = build_quarter_portfolio(
        fund=fund_a,
        report_date="2026-06-30",
        filing_batches=[
            (orig_filing, None, q2_rows),
            (amend_filing, "RESTATEMENT", amend_rows),
        ],
        include_options=False,
    )
    assert list(portfolio_restatement.holdings.keys()) == ["02079K305"]
    assert portfolio_restatement.total_value == 50_000


def test_parse_amendment_metadata_and_quarter_selection() -> None:
    primary_xml = """
    <edgarSubmission xmlns="http://www.sec.gov/edgar/thirteenffiler">
      <formData>
        <coverPage>
          <amendmentInfo>
            <isAmendment>true</isAmendment>
            <amendmentType>NEW HOLDINGS</amendmentType>
          </amendmentInfo>
        </coverPage>
      </formData>
    </edgarSubmission>
    """
    is_amend, amend_type = parse_amendment_metadata(primary_xml)
    assert is_amend is True
    assert amend_type == "NEW HOLDINGS"

    filings = [
        FilingRecord("0001336528", "acc-q0", "13F-HR", "2026-02-14", "2025-12-31"),
        FilingRecord("0001336528", "acc-q1", "13F-HR", "2026-05-15", "2026-03-31"),
        FilingRecord("0001336528", "acc-q2-old-cik", "13F-HR", "2026-08-14", "2026-06-30"),
        FilingRecord("0002026053", "acc-q2-new-cik", "13F-HR", "2026-08-14", "2026-06-30"),
        FilingRecord("0002026053", "acc-q2-amend", "13F-HR/A", "2026-08-20", "2026-06-30"),
    ]
    selected = select_recent_quarter_filings(filings, num_quarters=2, preferred_cik="0002026053")
    assert [rd for rd, _ in selected] == ["2026-03-31", "2026-06-30"]
    assert [f.accession_number for f in selected[0][1]] == ["acc-q1"]
    assert [f.accession_number for f in selected[1][1]] == ["acc-q2-new-cik", "acc-q2-amend"]


def test_fund_position_changes_and_metrics() -> None:
    fund_a = _make_fund("fund_a", "Fund A", "0001000001", "group_1", "초장기 혁신 성장")
    q1_rec = FilingRecord("0001000001", "acc-1", "13F-HR", "2026-05-15", "2026-03-31")
    q2_rec = FilingRecord("0001000001", "acc-2", "13F-HR", "2026-08-14", "2026-06-30")

    prev_q = build_quarter_portfolio(
        fund_a, "2026-03-31", [(q1_rec, None, parse_infotable_xml(_load_fixture("fund_a_q1_infotable.xml")))]
    )
    curr_q = build_quarter_portfolio(
        fund_a, "2026-06-30", [(q2_rec, None, parse_infotable_xml(_load_fixture("fund_a_q2_infotable.xml")))]
    )

    # Q1 equity total = 300k + 400k + 50k + 50k = 800k
    # Q2 equity total = 360k + 420k + 60k + 160k = 1,000k
    assert prev_q.total_value == 800_000
    assert curr_q.total_value == 1_000_000

    analysis = analyze_fund(prev_q, curr_q, _sample_ticker_map())
    pos_by_cusip = {p.cusip: p for p in analysis.positions}

    assert analysis.summary_counts == {
        "NEW": 1,
        "ADD": 1,
        "REDUCE": 1,
        "HOLD": 1,
        "EXIT": 1,
        "total_active_positions": 4,
    }

    # MSFT: HOLD, rank 1 (420k / 1,000k = 42.0%, prev 400k / 800k = 50.0% => -8.0%p)
    msft = pos_by_cusip["594918104"]
    assert msft.status == "HOLD"
    assert msft.rank == 1
    assert msft.current_weight_pct == pytest.approx(42.0)
    assert msft.prev_weight_pct == pytest.approx(50.0)
    assert msft.weight_change_pp == pytest.approx(-8.0)
    assert msft.share_change_pct == pytest.approx(0.0)

    # AAPL: ADD (+20%), rank 2 (360k / 1,000k = 36.0%, prev 300k / 800k = 37.5% => -1.5%p)
    aapl = pos_by_cusip["037833100"]
    assert aapl.status == "ADD"
    assert aapl.rank == 2
    assert aapl.prev_shares == 1500
    assert aapl.curr_shares == 1800
    assert aapl.share_change_pct == pytest.approx(20.0)
    assert aapl.current_weight_pct == pytest.approx(36.0)
    assert aapl.weight_change_pp == pytest.approx(-1.5)

    # AMZN: NEW, rank 3 (160k / 1,000k = 16.0%)
    amzn = pos_by_cusip["023135106"]
    assert amzn.status == "NEW"
    assert amzn.rank == 3
    assert amzn.share_change_pct is None
    assert amzn.current_weight_pct == pytest.approx(16.0)
    assert amzn.weight_change_pp == pytest.approx(16.0)

    # NVDA: REDUCE (-20%), rank 4 (60k / 1,000k = 6.0%, prev 6.25% => -0.25%p)
    nvda = pos_by_cusip["67066G104"]
    assert nvda.status == "REDUCE"
    assert nvda.rank == 4
    assert nvda.share_change_pct == pytest.approx(-20.0)
    assert nvda.weight_change_pp == pytest.approx(-0.25)

    # INTC: EXIT, rank None
    intc = pos_by_cusip["458140100"]
    assert intc.status == "EXIT"
    assert intc.rank is None
    assert intc.share_change_pct == pytest.approx(-100.0)
    assert intc.current_weight_pct == pytest.approx(0.0)
    assert intc.weight_change_pp == pytest.approx(-6.25)


def test_consensus_overall_and_by_group_sorting() -> None:
    ticker_map = _sample_ticker_map()
    fund_a = _make_fund("fund_a", "Fund A", "0001000001", "group_1", "초장기 혁신 성장")
    fund_b = _make_fund("fund_b", "Fund B", "0001000002", "group_1", "초장기 혁신 성장")
    fund_c = _make_fund("fund_c", "Fund C", "0001000003", "group_3", "고확신 집중 가치")

    def _run(fund: FundConfig, q1_file: str, q2_file: str):
        r1 = FilingRecord(fund.cik, f"{fund.fund_id}-1", "13F-HR", "2026-05-15", "2026-03-31")
        r2 = FilingRecord(fund.cik, f"{fund.fund_id}-2", "13F-HR", "2026-08-14", "2026-06-30")
        p1 = build_quarter_portfolio(fund, "2026-03-31", [(r1, None, parse_infotable_xml(_load_fixture(q1_file)))])
        p2 = build_quarter_portfolio(fund, "2026-06-30", [(r2, None, parse_infotable_xml(_load_fixture(q2_file)))])
        return analyze_fund(p1, p2, ticker_map)

    fa = _run(fund_a, "fund_a_q1_infotable.xml", "fund_a_q2_infotable.xml")
    fb = _run(fund_b, "fund_b_q1_infotable.xml", "fund_b_q2_infotable.xml")
    fc = _run(fund_c, "fund_c_q1_infotable.xml", "fund_c_q2_infotable.xml")

    overall = analyze_consensus([fa, fb, fc], min_holders=2, add_threshold_pct=10.0)
    # Expected sorting by bullish_fund_count (NEW or ADD >= 10%):
    # 1. AMZN: bullish=3 (A NEW, B NEW, C NEW), holders=3
    # 2. AAPL: bullish=2 (A +20%, B +25%), holders=2
    # 3. MSFT: bullish=0 (A HOLD, B +4%, C HOLD), holders=3
    assert [c.ticker for c in overall] == ["AMZN", "AAPL", "MSFT"]
    assert overall[0].bullish_fund_count == 3
    assert overall[0].new_count == 3
    assert overall[1].bullish_fund_count == 2
    assert overall[1].add_10pct_plus_count == 2
    assert overall[2].bullish_fund_count == 0
    assert overall[2].holder_count == 3

    report = build_full_report(
        fund_analyses=[fa, fb, fc],
        groups_meta=[
            {"id": "group_1", "name": "초장기 혁신 성장"},
            {"id": "group_3", "name": "고확신 집중 가치"},
        ],
    )
    g1_consensus = report["consensus"]["by_group"]["group_1"]["consensus_holdings"]
    # In Group 1: AAPL (bullish=2, total_value=620k) ranks ahead of AMZN (bullish=2, total_value=290k)
    assert [c["ticker"] for c in g1_consensus] == ["AAPL", "AMZN", "MSFT"]
    assert report["consensus"]["by_group"]["group_3"]["consensus_count"] == 0


def test_openfigi_ticker_mapper_caching_and_fallback(tmp_path: Path) -> None:
    cache_file = tmp_path / "cusip_cache.json"

    best = select_best_figi_record(
        [
            {"ticker": "APC", "exchCode": "GR", "marketSector": "Equity", "securityType": "Common Stock"},
            {"ticker": "AAPL", "exchCode": "US", "marketSector": "Equity", "securityType": "Common Stock"},
        ]
    )
    assert best is not None
    assert best["ticker"] == "AAPL"

    mock_session = MagicMock()
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = [
        {"data": [{"ticker": "AAPL", "name": "APPLE INC", "exchCode": "US", "marketSector": "Equity", "securityType": "Common Stock"}]},
        {"warning": "No identifier found."},
    ]
    mock_session.post.return_value = mock_resp

    mapper = OpenFIGITickerMapper(cache_path=cache_file, rate_limit_seconds=0.0, session=mock_session)
    first_res = mapper.resolve_cusips(
        {
            "037833100": "APPLE INC",
            "999999999": "UNKNOWN CORP",
        }
    )

    assert first_res["037833100"].ticker == "AAPL"
    assert first_res["037833100"].source == "openfigi"
    assert first_res["999999999"].ticker == "UNKNOWN CORP"
    assert first_res["999999999"].source == "fallback_issuer"
    assert mock_session.post.call_count == 1
    assert cache_file.exists()

    # Second run loads from cache without making any OpenFIGI HTTP calls
    cached_json = json.loads(cache_file.read_text(encoding="utf-8"))
    assert cached_json["037833100"]["ticker"] == "AAPL"
    assert cached_json["999999999"]["status"] == "not_found"

    mapper2 = OpenFIGITickerMapper(cache_path=cache_file, rate_limit_seconds=0.0, session=mock_session)
    second_res = mapper2.resolve_cusips(
        {
            "037833100": "APPLE INC",
            "999999999": "UNKNOWN CORP",
        }
    )
    assert second_res["037833100"].ticker == "AAPL"
    assert second_res["037833100"].source == "cache"
    assert second_res["999999999"].ticker == "UNKNOWN CORP"
    assert mock_session.post.call_count == 1
