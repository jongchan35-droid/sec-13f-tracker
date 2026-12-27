from __future__ import annotations

import argparse
import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .analyzer import analyze_fund, build_full_report
from .edgar_fetcher import DEFAULT_USER_AGENT, EdgarFetcher
from .models import FundAnalysis, FundConfig, QuarterPortfolio
from .ticker_mapper import OpenFIGITickerMapper

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def load_funds_config(config_path: Path) -> Tuple[List[FundConfig], List[Dict[str, str]], Dict[str, Any]]:
    with config_path.open("r", encoding="utf-8") as f:
        raw = json.load(f)

    metadata = raw.get("metadata", {})
    groups_meta: List[Dict[str, str]] = []
    funds: List[FundConfig] = []

    for group in raw.get("groups", []):
        gid = str(group["id"])
        gname = str(group["name"])
        groups_meta.append({"id": gid, "name": gname})
        for fund in group.get("funds", []):
            funds.append(
                FundConfig(
                    fund_id=str(fund["id"]),
                    name=str(fund["name"]),
                    legal_name=str(fund.get("legal_name", fund["name"])),
                    cik=str(fund["cik"]),
                    group_id=gid,
                    group_name=gname,
                    fallback_ciks=tuple(str(c) for c in fund.get("fallback_ciks", [])),
                )
            )

    return funds, groups_meta, metadata


def setup_logging(log_dir: Path, verbose: bool = False) -> Path:
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / f"run_{datetime.now().strftime('%Y%m%d')}.log"
    level = logging.DEBUG if verbose else logging.INFO

    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler(log_file, encoding="utf-8"),
        ],
    )
    return log_file


def run_pipeline(
    config_path: Path = PROJECT_ROOT / "config" / "funds.json",
    output_path: Path = PROJECT_ROOT / "output" / "report_13f.json",
    cache_path: Path = PROJECT_ROOT / "data" / "cusip_cache.json",
    user_agent: Optional[str] = None,
    include_options: bool = False,
    fund_ids: Optional[Sequence[str]] = None,
    group_ids: Optional[Sequence[str]] = None,
    offline_mapper: bool = False,
    min_holders: int = 2,
) -> Dict[str, Any]:
    logger = logging.getLogger(__name__)
    funds, groups_meta, cfg_meta = load_funds_config(config_path)

    if group_ids:
        allowed_groups = {g.strip() for g in group_ids if g.strip()}
        funds = [f for f in funds if f.group_id in allowed_groups]
        groups_meta = [g for g in groups_meta if g["id"] in allowed_groups]

    if fund_ids:
        allowed_funds = {fid.strip() for fid in fund_ids if fid.strip()}
        funds = [f for f in funds if f.fund_id in allowed_funds]

    resolved_ua = (
        user_agent
        or os.environ.get("SEC_USER_AGENT")
        or cfg_meta.get("default_user_agent")
        or DEFAULT_USER_AGENT
    )
    rate_limit = float(cfg_meta.get("rate_limit_seconds", 0.2))

    fetcher = EdgarFetcher(user_agent=resolved_ua, rate_limit_seconds=rate_limit)
    mapper = OpenFIGITickerMapper(cache_path=cache_path, offline=offline_mapper)

    fetched_pairs: List[Tuple[FundConfig, QuarterPortfolio, QuarterPortfolio]] = []
    errors: List[Dict[str, str]] = []
    cusip_to_issuer: Dict[str, str] = {}

    for fund in funds:
        logger.info("Fetching recent 2 quarters for %s (CIK=%s)", fund.name, fund.normalized_cik)
        try:
            prev_q, curr_q = fetcher.fetch_recent_two_quarters(
                fund,
                include_options=include_options,
            )
            fetched_pairs.append((fund, prev_q, curr_q))
            for portfolio in (prev_q, curr_q):
                for holding in portfolio.holdings.values():
                    if holding.cusip not in cusip_to_issuer or not cusip_to_issuer[holding.cusip]:
                        cusip_to_issuer[holding.cusip] = holding.name_of_issuer
            logger.info(
                "Loaded %s: %s (%d positions) -> %s (%d positions)",
                fund.name,
                prev_q.report_date,
                len(prev_q.holdings),
                curr_q.report_date,
                len(curr_q.holdings),
            )
        except Exception as exc:
            logger.error("Failed to process %s: %s", fund.name, exc)
            errors.append({"fund_id": fund.fund_id, "fund_name": fund.name, "error": str(exc)})

    logger.info("Resolving tickers for %d unique CUSIPs...", len(cusip_to_issuer))
    ticker_map = mapper.resolve_cusips(cusip_to_issuer)

    fund_analyses: List[FundAnalysis] = []
    for _, prev_q, curr_q in fetched_pairs:
        analysis = analyze_fund(prev_q, curr_q, ticker_map)
        fund_analyses.append(analysis)

    report = build_full_report(
        fund_analyses=fund_analyses,
        groups_meta=groups_meta,
        include_options=include_options,
        min_holders=min_holders,
        errors=errors,
    )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8") as f:
        json.dump(report, f, indent=2, ensure_ascii=False)

    logger.info("Saved 13F analysis report to %s", output_path)
    return report


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="SEC EDGAR 13F-HR institutional holdings collector and consensus analyzer"
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=PROJECT_ROOT / "config" / "funds.json",
        help="Path to funds JSON config",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=PROJECT_ROOT / "output" / "report_13f.json",
        help="Path to output report JSON",
    )
    parser.add_argument(
        "--cache",
        type=Path,
        default=PROJECT_ROOT / "data" / "cusip_cache.json",
        help="Path to CUSIP ticker cache JSON",
    )
    parser.add_argument(
        "--user-agent",
        type=str,
        default=None,
        help="Custom SEC EDGAR User-Agent header (default: env SEC_USER_AGENT or config default)",
    )
    parser.add_argument(
        "--include-options",
        action="store_true",
        help="Include Put/Call option positions (excluded by default)",
    )
    parser.add_argument(
        "--funds",
        type=str,
        default=None,
        help="Optional comma-separated fund IDs to run",
    )
    parser.add_argument(
        "--groups",
        type=str,
        default=None,
        help="Optional comma-separated group IDs to run (e.g. group_1,group_3)",
    )
    parser.add_argument(
        "--offline-mapper",
        action="store_true",
        help="Skip OpenFIGI API calls and use local cache / issuer name fallback only",
    )
    parser.add_argument(
        "--min-holders",
        type=int,
        default=2,
        help="Minimum simultaneous holders for consensus reporting (default: 2)",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable debug logging",
    )
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    setup_logging(PROJECT_ROOT / "logs", verbose=args.verbose)
    fund_ids = args.funds.split(",") if args.funds else None
    group_ids = args.groups.split(",") if args.groups else None

    report = run_pipeline(
        config_path=args.config,
        output_path=args.output,
        cache_path=args.cache,
        user_agent=args.user_agent,
        include_options=args.include_options,
        fund_ids=fund_ids,
        group_ids=group_ids,
        offline_mapper=args.offline_mapper,
        min_holders=args.min_holders,
    )

    meta = report["metadata"]
    overall_top = report["consensus"]["overall"][:5]
    print(
        f"Completed: {meta['total_funds_analyzed']} funds analyzed, "
        f"{report['consensus']['overall_count']} overall consensus stocks, "
        f"{meta['error_count']} errors."
    )
    if overall_top:
        print("Top 5 Consensus (by NEW / >=10% ADD fund count):")
        for idx, item in enumerate(overall_top, start=1):
            print(
                f"  {idx}. {item['ticker']} ({item['cusip']}): "
                f"bullish={item['bullish_fund_count']} "
                f"(NEW={item['new_count']}, ADD>=10%={item['add_10pct_plus_count']}), "
                f"holders={item['holder_count']}, total_value=${item['total_value']:,}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
