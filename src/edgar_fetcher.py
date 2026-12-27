from __future__ import annotations

import logging
import re
import time
import xml.etree.ElementTree as ET
from collections import defaultdict
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import requests

from .models import FilingRecord, FundConfig, Holding, QuarterPortfolio, RawHolding

logger = logging.getLogger(__name__)

DEFAULT_USER_AGENT = "My13FTracker contact@example.com"
SUBMISSIONS_URL_TMPL = "https://data.sec.gov/submissions/CIK{cik}.json"
SUBMISSIONS_ARCHIVE_URL_TMPL = "https://data.sec.gov/submissions/{filename}"
ARCHIVES_BASE_URL_TMPL = "https://www.sec.gov/Archives/edgar/data/{cik_int}/{acc_nodash}/{filename}"

VALID_13F_FORMS = {"13F-HR", "13F-HR/A"}


def _local_tag(tag: str) -> str:
    """Strip XML namespace and return lowercase local tag name."""
    if "}" in tag:
        return tag.rsplit("}", 1)[1].lower()
    return tag.lower()


def _normalize_cusip(raw_cusip: str) -> str:
    return re.sub(r"\s+", "", raw_cusip).upper()


def _parse_int_amount(raw_value: str) -> int:
    cleaned = raw_value.strip().replace(",", "")
    if not cleaned:
        return 0
    return int(round(float(cleaned)))


def parse_infotable_xml(xml_text: str) -> List[RawHolding]:
    """Parse SEC 13F informationTable XML into RawHolding entries.

    Handles arbitrary XML namespaces across SEC schema versions.
    """
    xml_text = xml_text.lstrip("\ufeff \t\r\n")
    root = ET.fromstring(xml_text)

    if _local_tag(root.tag) != "informationtable":
        raise ValueError(f"Expected <informationTable> root tag, got <{root.tag}>")

    holdings: List[RawHolding] = []
    for elem in root:
        if _local_tag(elem.tag) != "infotable":
            continue

        name_of_issuer = ""
        title_of_class = ""
        cusip = ""
        value = 0
        shares = 0
        share_type = "SH"
        put_call: Optional[str] = None
        investment_discretion = ""
        other_manager = ""

        for child in elem:
            tag = _local_tag(child.tag)
            text = (child.text or "").strip()

            if tag == "nameofissuer":
                name_of_issuer = text
            elif tag == "titleofclass":
                title_of_class = text
            elif tag == "cusip":
                cusip = _normalize_cusip(text)
            elif tag == "value":
                value = _parse_int_amount(text)
            elif tag == "shrsorprnamt":
                for sub in child:
                    sub_tag = _local_tag(sub.tag)
                    sub_text = (sub.text or "").strip()
                    if sub_tag == "sshprnamt":
                        shares = _parse_int_amount(sub_text)
                    elif sub_tag == "sshprnamttype" and sub_text:
                        share_type = sub_text.upper()
            elif tag == "putcall":
                put_call = text.upper() if text else None
            elif tag == "investmentdiscretion":
                investment_discretion = text
            elif tag == "othermanager":
                other_manager = text

        if not cusip:
            continue

        holdings.append(
            RawHolding(
                cusip=cusip,
                name_of_issuer=name_of_issuer,
                title_of_class=title_of_class,
                value=value,
                shares=shares,
                share_type=share_type,
                put_call=put_call,
                investment_discretion=investment_discretion,
                other_manager=other_manager,
            )
        )

    return holdings


def parse_amendment_metadata(primary_doc_xml: str) -> Tuple[bool, Optional[str]]:
    """Extract (is_amendment, amendment_type) from a 13F primary_doc.xml."""
    try:
        root = ET.fromstring(primary_doc_xml.lstrip("\ufeff \t\r\n"))
    except ET.ParseError:
        return False, None

    is_amendment = False
    amendment_type: Optional[str] = None

    for elem in root.iter():
        tag = _local_tag(elem.tag)
        text = (elem.text or "").strip()
        if tag == "isamendment":
            is_amendment = text.lower() in {"true", "1", "yes"}
        elif tag == "amendmenttype" and text:
            amendment_type = text.upper()

    return is_amendment, amendment_type


def aggregate_holdings(
    raw_holdings: Sequence[RawHolding],
    include_options: bool = False,
) -> Tuple[Dict[str, Holding], int]:
    """Filter options (unless include_options=True) and sum rows sharing the same CUSIP."""
    aggregated: Dict[str, Holding] = {}
    excluded_option_rows = 0

    for raw in raw_holdings:
        if raw.put_call and not include_options:
            excluded_option_rows += 1
            continue

        if raw.shares <= 0 and raw.value <= 0:
            continue

        put_call = raw.put_call.upper() if raw.put_call else None
        key = f"{raw.cusip}:{put_call}" if put_call else raw.cusip

        existing = aggregated.get(key)
        if existing is None:
            aggregated[key] = Holding(
                cusip=raw.cusip,
                name_of_issuer=raw.name_of_issuer,
                title_of_class=raw.title_of_class,
                value=raw.value,
                shares=raw.shares,
                share_type=raw.share_type,
                put_call=put_call,
                row_count=1,
            )
        else:
            existing.shares += raw.shares
            existing.value += raw.value
            existing.row_count += 1
            if not existing.name_of_issuer and raw.name_of_issuer:
                existing.name_of_issuer = raw.name_of_issuer

    return aggregated, excluded_option_rows


def build_quarter_portfolio(
    fund: FundConfig,
    report_date: str,
    filing_batches: Sequence[Tuple[FilingRecord, Optional[str], Sequence[RawHolding]]],
    include_options: bool = False,
) -> QuarterPortfolio:
    """Apply chronological 13F-HR and 13F-HR/A filings for one quarter and aggregate holdings.

    Amendment semantics per SEC Form 13F instructions:
      - RESTATEMENT: replaces prior rows for the quarter.
      - NEW HOLDINGS: appends newly disclosed (e.g., formerly confidential) rows to prior rows.
      - If an amendment does not specify amendmentType, default to RESTATEMENT.
    """
    ordered = sorted(
        filing_batches,
        key=lambda item: (item[0].filing_date, item[0].accession_number),
    )

    accumulated_rows: List[RawHolding] = []
    filing_dates: List[str] = []
    accession_numbers: List[str] = []
    forms: List[str] = []
    amendment_applied = False
    amendment_types: List[str] = []

    for filing, amendment_type, rows in ordered:
        filing_dates.append(filing.filing_date)
        accession_numbers.append(filing.accession_number)
        forms.append(filing.form)

        if filing.is_amendment:
            amendment_applied = True
            resolved_type = (amendment_type or "RESTATEMENT").upper()
            amendment_types.append(resolved_type)
            if "NEW" in resolved_type:
                accumulated_rows.extend(rows)
            else:
                accumulated_rows = list(rows)
        else:
            accumulated_rows = list(rows)

    holdings, excluded_options = aggregate_holdings(
        accumulated_rows,
        include_options=include_options,
    )
    total_value = sum(h.value for h in holdings.values())

    return QuarterPortfolio(
        fund=fund,
        report_date=report_date,
        filing_dates=filing_dates,
        accession_numbers=accession_numbers,
        forms=forms,
        holdings=holdings,
        total_value=total_value,
        excluded_option_rows=excluded_options,
        amendment_applied=amendment_applied,
        amendment_types=amendment_types,
    )


def select_recent_quarter_filings(
    filings: Sequence[FilingRecord],
    num_quarters: int = 2,
    preferred_cik: Optional[str] = None,
) -> List[Tuple[str, List[FilingRecord]]]:
    """Group 13F-HR and 13F-HR/A filings by report_date and return the latest N quarters.

    Returns a list sorted chronologically (oldest -> newest), e.g. [previous_quarter, current_quarter].
    When multiple CIKs exist for the same report_date (e.g., corporate transition), prefer preferred_cik.
    """
    by_quarter: Dict[str, List[FilingRecord]] = defaultdict(list)
    for rec in filings:
        if rec.form.upper() not in VALID_13F_FORMS or not rec.report_date:
            continue
        by_quarter[rec.report_date].append(rec)

    selected_dates = sorted(by_quarter.keys(), reverse=True)[:num_quarters]
    selected_dates.sort()  # Chronological order: [previous, current]

    result: List[Tuple[str, List[FilingRecord]]] = []
    for report_date in selected_dates:
        quarter_recs = by_quarter[report_date]
        if preferred_cik:
            pref_norm = preferred_cik.strip().zfill(10)
            pref_recs = [r for r in quarter_recs if r.cik.strip().zfill(10) == pref_norm]
            if pref_recs:
                quarter_recs = pref_recs

        # Deduplicate by accession_number and sort chronologically
        deduped = {r.accession_number: r for r in quarter_recs}
        ordered = sorted(
            deduped.values(),
            key=lambda r: (r.filing_date, r.accession_number),
        )
        result.append((report_date, ordered))

    return result


class EdgarFetcher:
    """SEC EDGAR 13F-HR / 13F-HR/A client with strict User-Agent and rate limiting."""

    def __init__(
        self,
        user_agent: str = DEFAULT_USER_AGENT,
        rate_limit_seconds: float = 0.2,
        timeout: float = 30.0,
        max_retries: int = 3,
        max_archive_files: int = 5,
        session: Optional[requests.Session] = None,
    ) -> None:
        if not user_agent or not user_agent.strip():
            raise ValueError("SEC EDGAR requires a non-empty custom User-Agent header.")
        self.user_agent = user_agent.strip()
        self.rate_limit_seconds = max(0.2, float(rate_limit_seconds))
        self.timeout = timeout
        self.max_retries = max_retries
        self.max_archive_files = max_archive_files
        self.session = session or requests.Session()
        self.session.headers.update(
            {
                "User-Agent": self.user_agent,
                "Accept-Encoding": "gzip, deflate",
            }
        )
        self._last_request_ts: Optional[float] = None

    def _throttle(self) -> None:
        if self._last_request_ts is not None:
            elapsed = time.monotonic() - self._last_request_ts
            remaining = self.rate_limit_seconds - elapsed
            if remaining > 0:
                time.sleep(remaining)
        self._last_request_ts = time.monotonic()

    def _get(self, url: str) -> requests.Response:
        last_error: Optional[Exception] = None
        for attempt in range(1, self.max_retries + 1):
            self._throttle()
            try:
                resp = self.session.get(url, timeout=self.timeout)
                if resp.status_code in {429, 500, 502, 503, 504}:
                    backoff = max(self.rate_limit_seconds * (2**attempt), 1.0)
                    retry_after = resp.headers.get("Retry-After")
                    if retry_after and retry_after.isdigit():
                        backoff = max(backoff, float(retry_after))
                    logger.warning(
                        "SEC transient status %s for %s (attempt %d/%d); sleeping %.1fs",
                        resp.status_code,
                        url,
                        attempt,
                        self.max_retries,
                        backoff,
                    )
                    time.sleep(backoff)
                    continue
                resp.raise_for_status()
                return resp
            except requests.RequestException as exc:
                last_error = exc
                if attempt < self.max_retries:
                    backoff = max(self.rate_limit_seconds * (2**attempt), 1.0)
                    logger.warning(
                        "SEC request error for %s (attempt %d/%d): %s; sleeping %.1fs",
                        url,
                        attempt,
                        self.max_retries,
                        exc,
                        backoff,
                    )
                    time.sleep(backoff)
                else:
                    raise

        raise RuntimeError(f"Failed to fetch {url} after {self.max_retries} attempts: {last_error}")

    @staticmethod
    def _extract_13f_from_columnar(cik: str, block: Dict[str, Any]) -> List[FilingRecord]:
        forms = block.get("form", [])
        accessions = block.get("accessionNumber", [])
        filing_dates = block.get("filingDate", [])
        report_dates = block.get("reportDate", [])
        primary_docs = block.get("primaryDocument", [])

        records: List[FilingRecord] = []
        count = min(len(forms), len(accessions), len(filing_dates), len(report_dates))
        for i in range(count):
            form = str(forms[i]).strip().upper()
            if form not in VALID_13F_FORMS:
                continue
            report_date = str(report_dates[i]).strip()
            if not report_date:
                continue
            primary_doc = str(primary_docs[i]).strip() if i < len(primary_docs) else ""
            records.append(
                FilingRecord(
                    cik=cik,
                    accession_number=str(accessions[i]).strip(),
                    form=form,
                    filing_date=str(filing_dates[i]).strip(),
                    report_date=report_date,
                    primary_document=primary_doc,
                )
            )
        return records

    def list_13f_filings(self, cik: str, min_quarters: int = 2) -> List[FilingRecord]:
        """Fetch 13F-HR and 13F-HR/A filing metadata for a single CIK.

        Automatically paginates into historical submission archive files when
        high-volume filers push prior-quarter 13F filings out of `filings.recent`.
        """
        norm_cik = cik.strip().zfill(10)
        url = SUBMISSIONS_URL_TMPL.format(cik=norm_cik)
        data = self._get(url).json()

        filings_section = data.get("filings", {})
        recent = filings_section.get("recent", {})
        records = self._extract_13f_from_columnar(norm_cik, recent)

        distinct_dates = {r.report_date for r in records}
        archive_files = filings_section.get("files", [])

        for archive in archive_files[: self.max_archive_files]:
            if len(distinct_dates) >= min_quarters + 1:
                break
            filename = archive.get("name")
            if not filename:
                continue
            archive_url = SUBMISSIONS_ARCHIVE_URL_TMPL.format(filename=filename)
            logger.debug("Checking archived submissions %s for CIK %s", filename, norm_cik)
            archive_data = self._get(archive_url).json()
            more_records = self._extract_13f_from_columnar(norm_cik, archive_data)
            records.extend(more_records)
            distinct_dates.update(r.report_date for r in more_records)

        return records

    def _fetch_primary_doc_amendment_type(self, filing: FilingRecord) -> Optional[str]:
        if not filing.is_amendment:
            return None
        primary_name = filing.primary_document.rsplit("/", 1)[-1] if filing.primary_document else "primary_doc.xml"
        url = ARCHIVES_BASE_URL_TMPL.format(
            cik_int=filing.cik_int_str,
            acc_nodash=filing.accession_no_nodash,
            filename=primary_name,
        )
        try:
            resp = self._get(url)
            _, amendment_type = parse_amendment_metadata(resp.text)
            return amendment_type
        except Exception as exc:
            logger.warning(
                "Could not read primary_doc (%s) for amendment %s: %s; defaulting to RESTATEMENT",
                primary_name,
                filing.accession_number,
                exc,
            )
            return "RESTATEMENT"

    def _find_and_fetch_infotable_xml(self, filing: FilingRecord) -> str:
        index_url = ARCHIVES_BASE_URL_TMPL.format(
            cik_int=filing.cik_int_str,
            acc_nodash=filing.accession_no_nodash,
            filename="index.json",
        )
        index_data = self._get(index_url).json()
        items = index_data.get("directory", {}).get("item", [])

        primary_basename = (
            filing.primary_document.rsplit("/", 1)[-1].lower()
            if filing.primary_document
            else "primary_doc.xml"
        )

        xml_candidates: List[str] = []
        for item in items:
            name = str(item.get("name", ""))
            lower = name.lower()
            if not lower.endswith(".xml"):
                continue
            if lower in {primary_basename, "primary_doc.xml", "filingsummary.xml"}:
                continue
            if re.match(r"^r\d+\.xml$", lower):
                continue
            xml_candidates.append(name)

        def _candidate_priority(filename: str) -> Tuple[int, str]:
            low = filename.lower()
            if "infotable" in low or "informationtable" in low:
                return (0, low)
            if "table" in low or "13f" in low or "form13f" in low:
                return (1, low)
            return (2, low)

        xml_candidates.sort(key=_candidate_priority)

        for candidate in xml_candidates:
            file_url = ARCHIVES_BASE_URL_TMPL.format(
                cik_int=filing.cik_int_str,
                acc_nodash=filing.accession_no_nodash,
                filename=candidate,
            )
            resp = self._get(file_url)
            text = resp.text
            # Verify root tag is <informationTable>
            try:
                root = ET.fromstring(text.lstrip("\ufeff \t\r\n"))
                if _local_tag(root.tag) == "informationtable":
                    return text
            except ET.ParseError:
                continue

        raise FileNotFoundError(
            f"No valid 13F informationTable XML found in filing {filing.accession_number} (CIK {filing.cik})"
        )

    def fetch_recent_two_quarters(
        self,
        fund: FundConfig,
        include_options: bool = False,
    ) -> Tuple[QuarterPortfolio, QuarterPortfolio]:
        """Fetch and build (previous_quarter, current_quarter) portfolios for a fund."""
        all_filings: List[FilingRecord] = []
        for cik in fund.all_ciks:
            try:
                cik_filings = self.list_13f_filings(cik, min_quarters=2)
                all_filings.extend(cik_filings)
            except Exception as exc:
                logger.warning("Failed to list 13F filings for %s (CIK %s): %s", fund.name, cik, exc)

        selected = select_recent_quarter_filings(
            all_filings,
            num_quarters=2,
            preferred_cik=fund.normalized_cik,
        )
        if len(selected) < 2:
            raise ValueError(
                f"Expected at least 2 recent 13F quarters for {fund.name} ({fund.all_ciks}), "
                f"found {len(selected)}."
            )

        portfolios: List[QuarterPortfolio] = []
        for report_date, quarter_filings in selected:
            batches: List[Tuple[FilingRecord, Optional[str], List[RawHolding]]] = []
            for filing in quarter_filings:
                amendment_type = self._fetch_primary_doc_amendment_type(filing)
                xml_text = self._find_and_fetch_infotable_xml(filing)
                raw_rows = parse_infotable_xml(xml_text)
                batches.append((filing, amendment_type, raw_rows))

            portfolio = build_quarter_portfolio(
                fund=fund,
                report_date=report_date,
                filing_batches=batches,
                include_options=include_options,
            )
            portfolios.append(portfolio)

        return portfolios[0], portfolios[1]
