from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import requests

from .models import TickerResolution

logger = logging.getLogger(__name__)

OPENFIGI_MAPPING_URL = "https://api.openfigi.com/v3/mapping"
US_PRIMARY_EXCH_CODES = {"US"}
US_REGIONAL_EXCH_CODES = {"UN", "UW", "UQ", "UR", "UA", "UP"}
PREFERRED_SECURITY_TYPES_2 = {"Common Stock", "Depositary Receipt", "REIT"}
PREFERRED_SECURITY_TYPES = {"Common Stock", "ADR", "ETP", "REIT", "Open-End Fund"}
DEPRIORITIZED_SECURITY_TYPES = {"Warrant", "Right", "Unit", "Preference", "Preferred Stock"}


def select_best_figi_record(records: Sequence[Mapping[str, Any]]) -> Optional[Mapping[str, Any]]:
    """Rank OpenFIGI candidate records to select the best US equity ticker."""
    candidates = [r for r in records if str(r.get("ticker", "")).strip()]
    if not candidates:
        return None

    def _score(rec: Mapping[str, Any]) -> Tuple[int, int, int, int, int]:
        exch = str(rec.get("exchCode", "")).upper()
        sec_type = str(rec.get("securityType", ""))
        sec_type2 = str(rec.get("securityType2", ""))
        market_sec = str(rec.get("marketSector", ""))
        ticker = str(rec.get("ticker", "")).strip()

        exch_rank = 2
        if exch in US_PRIMARY_EXCH_CODES:
            exch_rank = 0
        elif exch in US_REGIONAL_EXCH_CODES:
            exch_rank = 1

        market_rank = 0 if market_sec == "Equity" else 1

        type_rank = 1
        if sec_type2 in PREFERRED_SECURITY_TYPES_2 or sec_type in PREFERRED_SECURITY_TYPES:
            type_rank = 0
        elif sec_type in DEPRIORITIZED_SECURITY_TYPES or sec_type2 in DEPRIORITIZED_SECURITY_TYPES:
            type_rank = 2

        # Prefer clean short tickers without spaces/slashes (e.g., AAPL over AAPL/WI)
        clean_ticker_rank = 0 if (" " not in ticker and "/" not in ticker) else 1

        return (exch_rank, market_rank, type_rank, clean_ticker_rank, len(ticker))

    return min(candidates, key=_score)


class OpenFIGITickerMapper:
    """Maps CUSIPs to US stock tickers via OpenFIGI API with local JSON caching."""

    def __init__(
        self,
        cache_path: Path | str = Path("data/cusip_cache.json"),
        api_key: Optional[str] = None,
        batch_size: Optional[int] = None,
        rate_limit_seconds: Optional[float] = None,
        timeout: float = 30.0,
        max_retries: int = 3,
        offline: bool = False,
        session: Optional[requests.Session] = None,
    ) -> None:
        self.cache_path = Path(cache_path)
        self.api_key = api_key if api_key is not None else os.environ.get("OPENFIGI_API_KEY")
        self.batch_size = batch_size or (100 if self.api_key else 10)
        self.rate_limit_seconds = (
            float(rate_limit_seconds)
            if rate_limit_seconds is not None
            else (0.3 if self.api_key else 2.5)
        )
        self.timeout = timeout
        self.max_retries = max_retries
        self.offline = offline
        self.session = session or requests.Session()
        self._last_request_ts: Optional[float] = None
        self._cache: Dict[str, Dict[str, Any]] = self._load_cache()

    def _load_cache(self) -> Dict[str, Dict[str, Any]]:
        if not self.cache_path.exists():
            return {}
        try:
            with self.cache_path.open("r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except Exception as exc:
            logger.warning("Failed to read CUSIP cache %s: %s", self.cache_path, exc)
        return {}

    def save_cache(self) -> None:
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.cache_path.with_suffix(".tmp")
        with tmp_path.open("w", encoding="utf-8") as f:
            json.dump(self._cache, f, indent=2, ensure_ascii=False, sort_keys=True)
        tmp_path.replace(self.cache_path)

    def _throttle(self) -> None:
        if self._last_request_ts is not None:
            elapsed = time.monotonic() - self._last_request_ts
            remaining = self.rate_limit_seconds - elapsed
            if remaining > 0:
                time.sleep(remaining)
        self._last_request_ts = time.monotonic()

    def _query_batch(self, cusips: Sequence[str]) -> Optional[List[Dict[str, Any]]]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["X-OPENFIGI-APIKEY"] = self.api_key

        payload = [{"idType": "ID_CUSIP", "idValue": cusip} for cusip in cusips]

        for attempt in range(1, self.max_retries + 1):
            self._throttle()
            try:
                resp = self.session.post(
                    OPENFIGI_MAPPING_URL,
                    headers=headers,
                    json=payload,
                    timeout=self.timeout,
                )
                if resp.status_code == 429:
                    retry_after = resp.headers.get("Retry-After")
                    wait_sec = float(retry_after) if (retry_after and retry_after.isdigit()) else max(6.0 * attempt, 10.0)
                    logger.warning(
                        "OpenFIGI rate limited (429) on batch of %d (attempt %d/%d); sleeping %.1fs",
                        len(cusips),
                        attempt,
                        self.max_retries,
                        wait_sec,
                    )
                    time.sleep(wait_sec)
                    continue
                if resp.status_code in {500, 502, 503, 504}:
                    wait_sec = 2.0 * attempt
                    logger.warning(
                        "OpenFIGI server error %s (attempt %d/%d); sleeping %.1fs",
                        resp.status_code,
                        attempt,
                        self.max_retries,
                        wait_sec,
                    )
                    time.sleep(wait_sec)
                    continue
                resp.raise_for_status()
                data = resp.json()
                if isinstance(data, list) and len(data) == len(cusips):
                    return data
                logger.warning("Unexpected OpenFIGI response shape for batch: %s", type(data))
                return None
            except requests.RequestException as exc:
                logger.warning(
                    "OpenFIGI request error (attempt %d/%d): %s",
                    attempt,
                    self.max_retries,
                    exc,
                )
                if attempt < self.max_retries:
                    time.sleep(2.0 * attempt)

        return None

    def resolve_cusips(
        self,
        cusip_to_issuer: Mapping[str, str],
        refresh_not_found: bool = False,
    ) -> Dict[str, TickerResolution]:
        """Resolve CUSIPs to TickerResolution using local cache first, then OpenFIGI."""
        results: Dict[str, TickerResolution] = {}
        to_query: List[str] = []

        for raw_cusip, issuer_name in cusip_to_issuer.items():
            cusip = raw_cusip.strip().upper()
            fallback = issuer_name.strip() or cusip
            cached = self._cache.get(cusip)

            if cached is not None:
                status = cached.get("status")
                ticker = str(cached.get("ticker", "")).strip()
                if status == "mapped" and ticker:
                    results[cusip] = TickerResolution(
                        cusip=cusip,
                        ticker=ticker,
                        source="cache",
                        mapped_name=cached.get("name"),
                        exch_code=cached.get("exch_code"),
                        security_type=cached.get("security_type"),
                    )
                    continue
                if status == "not_found" and not refresh_not_found:
                    results[cusip] = TickerResolution(
                        cusip=cusip,
                        ticker=fallback,
                        source="fallback_issuer",
                    )
                    continue

            to_query.append(cusip)

        if to_query and not self.offline:
            logger.info(
                "Querying OpenFIGI for %d uncached CUSIPs (cache hits: %d)",
                len(to_query),
                len(results),
            )
            now_iso = datetime.now(timezone.utc).isoformat()
            cache_dirty = False

            for i in range(0, len(to_query), self.batch_size):
                batch = to_query[i : i + self.batch_size]
                batch_resp = self._query_batch(batch)

                if batch_resp is None:
                    # Transient API failure: fallback without poisoning cache
                    for cusip in batch:
                        fallback = cusip_to_issuer.get(cusip, "").strip() or cusip
                        results[cusip] = TickerResolution(
                            cusip=cusip,
                            ticker=fallback,
                            source="fallback_issuer",
                        )
                    continue

                for cusip, item in zip(batch, batch_resp):
                    records = item.get("data", []) if isinstance(item, dict) else []
                    best = select_best_figi_record(records)
                    if best is not None:
                        ticker = str(best.get("ticker", "")).strip()
                        self._cache[cusip] = {
                            "ticker": ticker,
                            "name": best.get("name"),
                            "exch_code": best.get("exchCode"),
                            "security_type": best.get("securityType"),
                            "status": "mapped",
                            "updated_at": now_iso,
                        }
                        results[cusip] = TickerResolution(
                            cusip=cusip,
                            ticker=ticker,
                            source="openfigi",
                            mapped_name=best.get("name"),
                            exch_code=best.get("exchCode"),
                            security_type=best.get("securityType"),
                        )
                    else:
                        self._cache[cusip] = {
                            "ticker": None,
                            "status": "not_found",
                            "updated_at": now_iso,
                        }
                        fallback = cusip_to_issuer.get(cusip, "").strip() or cusip
                        results[cusip] = TickerResolution(
                            cusip=cusip,
                            ticker=fallback,
                            source="fallback_issuer",
                        )
                    cache_dirty = True

                if cache_dirty:
                    self.save_cache()
                    cache_dirty = False
        elif to_query and self.offline:
            for cusip in to_query:
                fallback = cusip_to_issuer.get(cusip, "").strip() or cusip
                results[cusip] = TickerResolution(
                    cusip=cusip,
                    ticker=fallback,
                    source="fallback_issuer",
                )

        return results
