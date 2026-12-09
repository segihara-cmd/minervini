"""괴리율 대시보드 JSON (Investing 목표가 + 네이버 현재가)."""

from __future__ import annotations

import math
import os
from datetime import datetime, timedelta, timezone

import pandas as pd

from config.settings import RAW_DIR
from pipeline.sector_target_summary import top_gap_stocks
from run_sector_analysis import run
from utils.ticker import normalize_ticker_code

KST = timezone(timedelta(hours=9))
TOP_N = 100

# 리포트 캐시가 오래되면 6개월 창이 비므로, 최소 종목 수를 채우는
# 가장 짧은 기간을 자동 선택한다 (6 → 9 → 12 → 18개월).
REPORTS_CACHE = RAW_DIR / "sector_investing_reports.csv"
MIN_ROWS = int(os.getenv("GAP_MIN_ROWS", "30"))
WINDOW_CANDIDATES = tuple(
    int(v) for v in os.getenv("GAP_WINDOW_CANDIDATES", "6,9,12,18").split(",") if v.strip()
)


def _clean(val):
    if val is None:
        return None
    try:
        if isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
            return None
    except TypeError:
        pass
    if pd.isna(val):
        return None
    return val


def pick_window_months(
    min_rows: int = MIN_ROWS,
    candidates: tuple[int, ...] = WINDOW_CANDIDATES,
) -> int:
    """캐시 리포트로 min_rows종목을 채우는 가장 짧은 분석 기간(개월)을 고른다.

    Investing 수집이 막힌 환경(클라우드 IP 403 등)에서는 캐시가 늙어가며
    6개월 창이 비므로, 표가 비지 않도록 창을 단계적으로 넓힌다.
    """
    default = candidates[0]
    try:
        df = pd.read_csv(
            REPORTS_CACHE,
            encoding="utf-8-sig",
            usecols=["ticker", "report_date", "source_region"],
        )
    except Exception:
        return default
    if df.empty:
        return default

    df = df[df["source_region"].astype(str).str.lower() == "foreign"]
    if df.empty:
        return default
    dates = pd.to_datetime(df["report_date"], errors="coerce")
    today = pd.Timestamp(datetime.now(KST).date())
    for months in candidates:
        cutoff = today - pd.Timedelta(days=months * 31)
        if df.loc[dates >= cutoff, "ticker"].nunique() >= min_rows:
            return months
    return candidates[-1]


def row_to_api_dict(row: pd.Series) -> dict:
    cross = bool(row.get("목표가변동_타기관"))
    basis = _clean(row.get("목표가변동기준")) or ""
    rev = _clean(row.get("목표가변동률"))
    return {
        "sector": _clean(row.get("산업")) or "",
        "name": _clean(row.get("종목명")) or "",
        "ticker": normalize_ticker_code(str(row.get("티커") or "")),
        "price": _clean(row.get("현재가")),
        "target": _clean(row.get("최근목표가")),
        "avgTarget6m": _clean(row.get("평균목표가_6M")),
        "highTarget6m": _clean(row.get("최고목표가_6M")),
        "lowTarget6m": _clean(row.get("최저목표가_6M")),
        "gap": _clean(row.get("괴리율_최근")),
        "revPct": rev,
        "revBasis": basis,
        "revCrossFirm": cross,
        "firm": _clean(row.get("최근증권사")) or "",
        "reportDate": _clean(row.get("최근발표일")) or "",
        "reportCount6m": _clean(row.get("리포트건수_6M")),
    }


def build_gap_payload(
    *,
    top_n: int = TOP_N,
    refresh_investing: bool = True,
    investing_parallel: int = 6,
    collect_missing: bool = True,
    months: int | None = None,
) -> dict:
    """Investing 목표가(또는 캐시) + 네이버 현재가 → Top N 괴리율 JSON."""
    window = months or pick_window_months()
    summary, meta = run(
        months=window,
        refresh_investing=refresh_investing,
        from_cache=True,
        skip_etf=True,
        top_gap=top_n,
        investing_parallel=investing_parallel,
        collect_missing=collect_missing,
        return_meta=True,
    )
    top = top_gap_stocks(summary, n=top_n)
    rows = [row_to_api_dict(r) for _, r in top.iterrows()]
    now = datetime.now(KST).strftime("%Y-%m-%d %H:%M KST")

    return {
        "updated": now,
        "count": len(rows),
        "title": f"목표주가 괴리율 Top {len(rows)} (Investing 해외)",
        "windowMonths": window,
        "refreshedTickers": meta.get("refreshed_tickers", 0),
        "totalTargets": meta.get("total_targets", 0),
        "pricesRefreshed": meta.get("prices_refreshed", 0),
        "priceSource": "naver",
        "rows": rows,
        "_live": True,
    }
