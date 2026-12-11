"""
KRX 전 종목 시세 목록 로더 (FinanceDataReader 우선 + 대체 경로).

배경
----
FinanceDataReader(fdr)의 ``StockListing("KRX")``는 data.krx.co.kr의 최근 영업일
(``max_work_dt``)을 조회한 뒤, 그 날짜의 목록 CSV를 GitHub 미러
(``FinanceData/fdr_krx_data_cache``)에서 받아 옵니다. 미러 CSV는 장 마감 후에야
올라오기 때문에, 장중(당일 파일이 아직 없는 시각)에는 ``HTTP Error 404``로 실패합니다.
→ 2026-12-11 10:03 / 10:24 KST 실행이 ``generate_gap.py``에서 죽은 원인.

그래서 아래 순서로 폴백합니다.

1. ``fdr.StockListing(market)`` — 평소 경로(당일 미러 CSV)
2. 미러 CSV 직접 조회 — 최근 영업일부터 며칠 거슬러 올라가며 **존재하는 최신 파일** 사용
   (보통 하루 전 종목 목록. 거래대금 순위 산정에는 충분)
3. 네이버 증권 모바일 API — 미러와 무관한 독립 소스(당일 시세, 시가총액순 페이지)

모두 실패하면 빈 DataFrame을 돌려주고, 호출부는 네이버 페이지 값 등 자체 보조 데이터로
계속 진행합니다(워크플로 중단 없음).
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from functools import lru_cache

import pandas as pd
import requests

logger = logging.getLogger(__name__)

KST = timezone(timedelta(hours=9))

COLUMNS = ["Code", "Name", "Market", "Amount", "Marcap"]

MIRROR_CSV_URL = (
    "https://raw.githubusercontent.com/FinanceData/fdr_krx_data_cache/"
    "refs/heads/master/data/listing/krx/{date}.csv"
)
KRX_WORK_DT_URL = (
    "http://data.krx.co.kr/comm/bldAttendant/executeForResourceBundle.cmd"
    "?baseName=krx.mdc.i18n.component&key=B128.bld"
)
NAVER_MARKET_VALUE_URL = (
    "https://m.stock.naver.com/api/stocks/marketValue/{market}"
    "?page={page}&pageSize=100&type=object"
)

_KRX_MARKET_ID = {"KRX": None, "KRX-MARCAP": None, "KOSPI": "STK", "KOSDAQ": "KSQ", "KONEX": "KNX"}
_NAVER_MARKETS = {"KOSPI": ["KOSPI"], "KOSDAQ": ["KOSDAQ"], "KONEX": ["KONEX"]}

REQUEST_TIMEOUT = 20
LOOKBACK_DAYS = 10
MAX_NAVER_PAGES = 40


def _headers() -> dict[str, str]:
    return {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "ko-KR,ko;q=0.9",
    }


def _to_number(series) -> pd.Series:
    if series is None:
        return pd.Series(dtype="float64")
    return pd.to_numeric(
        series.astype(str).str.replace(",", "", regex=False), errors="coerce"
    )


def _standardize(df: pd.DataFrame) -> pd.DataFrame:
    """Code/Name/Market/Amount/Marcap 5개 컬럼만 남기고 종목코드를 6자리로 맞춥니다."""
    out = pd.DataFrame(
        {
            "Code": df["Code"].astype(str).str.strip().str.zfill(6),
            "Name": df["Name"].astype(str) if "Name" in df.columns else "",
            "Market": df["Market"].astype(str) if "Market" in df.columns else "",
            "Amount": _to_number(df.get("Amount")).fillna(0.0),
            "Marcap": _to_number(df.get("Marcap")).fillna(0.0),
        }
    )
    out = out[out["Code"].str.isdigit()]
    return out.drop_duplicates("Code", keep="first").reset_index(drop=True)


def _filter_market(df: pd.DataFrame, market: str) -> pd.DataFrame:
    market_id = _KRX_MARKET_ID.get(market)
    if market_id and "MarketId" in df.columns:
        return df[df["MarketId"] == market_id].reset_index(drop=True)
    return df


def _from_fdr(market: str) -> pd.DataFrame:
    import FinanceDataReader as fdr

    return fdr.StockListing(market)


def _candidate_dates() -> list[str]:
    """최근 영업일(max_work_dt)부터 과거로 내려가는 후보 날짜 목록(YYYY-MM-DD)."""
    today = datetime.now(KST).date()
    dates: list[datetime.date] = []
    try:
        resp = requests.get(KRX_WORK_DT_URL, headers=_headers(), timeout=REQUEST_TIMEOUT)
        max_work_dt = resp.json()["result"]["output"][0]["max_work_dt"]
        dates.append(datetime.strptime(str(max_work_dt), "%Y%m%d").date())
    except Exception as exc:  # KRX 자체가 막혀도 아래 오늘 기준 탐색으로 동작
        logger.debug("KRX max_work_dt 조회 실패: %s", exc)
    dates.append(today)

    seen: list[str] = []
    for base in dates:
        for i in range(LOOKBACK_DAYS):
            day = base - timedelta(days=i)
            if day.weekday() >= 5:  # 주말 제외
                continue
            iso = day.strftime("%Y-%m-%d")
            if iso not in seen:
                seen.append(iso)
    return seen


def _from_mirror_csv(market: str) -> pd.DataFrame:
    """미러 CSV 중 존재하는 최신 파일을 사용합니다(장중 404 회피)."""
    for date_str in _candidate_dates():
        url = MIRROR_CSV_URL.format(date=date_str)
        try:
            resp = requests.get(url, headers=_headers(), timeout=REQUEST_TIMEOUT)
        except Exception as exc:
            logger.debug("미러 CSV %s 요청 실패: %s", date_str, exc)
            continue
        if resp.status_code != 200 or not resp.content:
            continue
        from io import BytesIO

        df = pd.read_csv(
            BytesIO(resp.content),
            dtype={"Code": str, "Dept": str, "ChangeCode": str, "MarketId": str},
        )
        df = _filter_market(df, market)
        if "Code" in df.columns and not df.empty:
            logger.info("KRX 목록 미러 CSV 사용: %s", date_str)
            return df
    raise RuntimeError("미러 CSV에서 사용 가능한 날짜를 찾지 못했습니다")


def _to_won(value: str) -> float:
    """네이버 모바일 API의 '1,441,812'(억원) → 원."""
    try:
        return float(str(value).replace(",", "")) * 100_000_000
    except (TypeError, ValueError):
        return 0.0


def _from_naver(market: str) -> pd.DataFrame:
    """네이버 증권 모바일 API(시가총액순)로 전 종목 목록을 만듭니다."""
    markets = _NAVER_MARKETS.get(market, ["KOSPI", "KOSDAQ"])
    rows: list[dict] = []
    for mkt in markets:
        total = None
        for page in range(1, MAX_NAVER_PAGES + 1):
            url = NAVER_MARKET_VALUE_URL.format(market=mkt, page=page)
            resp = requests.get(url, headers=_headers(), timeout=REQUEST_TIMEOUT)
            resp.raise_for_status()
            payload = resp.json()
            stocks = payload.get("stocks") or []
            if total is None:
                total = int(payload.get("totalCount") or 0)
            if not stocks:
                break
            for item in stocks:
                rows.append(
                    {
                        "Code": str(item.get("itemCode") or "").strip(),
                        "Name": str(item.get("stockName") or "").strip(),
                        "Market": mkt,
                        "Amount": _to_won(item.get("accumulatedTradingValue")),
                        "Marcap": _to_won(item.get("marketValue")),
                    }
                )
            if total and page * 100 >= total:
                break
    if not rows:
        return pd.DataFrame(columns=COLUMNS)
    return pd.DataFrame(rows)


@lru_cache(maxsize=4)
def _load_cached(market: str) -> pd.DataFrame:
    loaders = (
        ("FinanceDataReader", _from_fdr),
        ("FDR 미러 CSV", _from_mirror_csv),
        ("네이버 증권", _from_naver),
    )
    for label, loader in loaders:
        try:
            df = loader(market)
        except Exception as exc:
            logger.warning("KRX 종목 목록 %s 경로 실패: %s", label, exc)
            continue
        if df is None or len(df) == 0:
            continue
        result = _standardize(df)
        if not result.empty:
            logger.info("KRX 종목 목록 확보: %s (%d종목)", label, len(result))
            return result
    raise RuntimeError("사용 가능한 KRX 종목 목록 소스가 없습니다")


def load_krx_listing(market: str = "KRX") -> pd.DataFrame:
    """
    KRX 종목 목록(Code/Name/Market/Amount/Marcap).

    실패해도 예외를 던지지 않고 빈 DataFrame을 돌려줍니다. 호출부는 자체 보조 데이터
    (네이버 업종 페이지 값 등)로 계속 진행할 수 있습니다.
    """
    key = (market or "KRX").upper()
    try:
        return _load_cached(key).copy()
    except Exception as exc:
        logger.warning("KRX 종목 목록을 확보하지 못했습니다 — 보조 데이터로 계속: %s", exc)
        return pd.DataFrame(columns=COLUMNS)
