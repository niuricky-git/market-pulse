#!/usr/bin/env python3
"""
Automated daily market data fetcher & alert signal engine for GitHub Actions (V3.2).
Zero external dependencies (Python 3 standard library only).

Updates data/market_data.json and data/alert_state.json with:
  1. Yahoo Finance v8 Chart API (with retry, adjclose technicals, exchange-date prevClose):
     Global & Taiwan indices, FX rates, and tracked stocks.
  2. TWSE Open API (with per-table date tracking):
     Institutional spot net buy/sell (BFI82U), turnover (FMTQIK), and margin balance (MI_MARGN).
  3. TAIFEX OpenAPI (with report date extraction):
     Foreign TX futures net open interest.
  4. Google News RSS (zh-TW, GMT->Taipei timezone fix, 48h recency filter, strict catalyst matching).
  5. V3.2 Core-Floor Market & Stock Signal Engine:
     - Separate Confirmed Weekly Regime vs Daily Preview (prevents mid-week hysteresis pollution).
     - Both Taiwan Friday close & US Friday close (Sat AM Taipei) weekly confirmation windows.
     - Explicit structured stock triggers (eliminating fragile substring matching).
     - Relative chips scoring & stale-chips decoupling (prevents cross-date index/chips mixing).
     - Holiday-aware Data Health Circuit Breaker (preserving healthy state on freeze, per-stock
       staleness & corporate-action anomaly checks, cached TWSE holidays).
     - Edge-triggered + Cooldown alert deduplication (marked sent ONLY after send_alerts.py succeeds).
"""

from __future__ import annotations

import datetime as dt
import email.utils
import hashlib
import json
import math
import os
import pathlib
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parent.parent
DATA_PATH = ROOT / "data" / "market_data.json"
STATE_PATH = ROOT / "data" / "alert_state.json"
PENDING_ALERTS_PATH = pathlib.Path(
    os.environ.get("MARKET_PULSE_PENDING_ALERTS", "/tmp/market_pulse_new_alerts.json")
)

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

TZ_TAIPEI = dt.timezone(dt.timedelta(hours=8))

SIGNAL_META: dict[str, dict[str, Any]] = {
    "strong_buy": {"score": 3, "label": "強烈買進", "tone": "strong-buy", "dir": "buy"},
    "buy": {"score": 2, "label": "分批買進", "tone": "buy", "dir": "buy"},
    "hold_bull": {"score": 1, "label": "偏多續抱", "tone": "hold-bull", "dir": "hold"},
    "hold_wait": {"score": 0, "label": "觀望不殺低", "tone": "wait", "dir": "hold"},
    "trim_bounce": {"score": -1, "label": "逢彈減碼", "tone": "trim", "dir": "sell"},
    "sell": {"score": -2, "label": "建議賣出", "tone": "sell", "dir": "sell"},
    "strong_sell": {"score": -3, "label": "強烈建議賣出", "tone": "strong-sell", "dir": "sell"},
    "tax_sell": {"score": -2, "label": "留待抵稅賣出", "tone": "tax", "dir": "tax"},
}

# Pure event/catalyst keywords ONLY (company names are matched separately via stock newsKeywords)
HIGH_IMPACT_NEWS_KEYWORDS = (
    "財報", "法說", "營收創高", "創歷史新高", "暴跌", "暴漲", "重挫", "狂飆", "漲停", "跌停",
    "降評", "升評", "目標價", "出口管制", "禁令", "聽證會", "升息", "降息", "點陣圖",
    "關稅", "回購", "減資", "併購", "限空令", "黑天鵝", "反分割", "下市", "停工", "罷工",
    "FOMC", "CPI", "非農", "PPI", "日銀", "殖利率", "指引", "資本支出", "CapEx",
)

MACRO_NEWS_TOPICS = (
    "聯準會", "Fed", "FOMC", "CPI", "非農", "PPI", "台灣央行", "日本央行", "日銀",
    "美債", "殖利率", "關稅", "限空令", "費城半導體", "台股",
)

RETRYABLE_HTTP_CODES = {429, 500, 502, 503, 504}


def http_get(
    url: str, timeout: int = 15, verify_ssl: bool = True, retries: int = 3
) -> bytes:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept": "application/json, application/xml, text/xml, */*",
            "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
        },
    )
    ctx = None if verify_ssl else ssl._create_unverified_context()
    last_exc: Exception | None = None
    for attempt in range(max(1, retries)):
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if exc.code not in RETRYABLE_HTTP_CODES or attempt == retries - 1:
                raise
            time.sleep(0.8 * (2**attempt))
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_exc = exc
            if attempt == retries - 1:
                raise
            time.sleep(0.8 * (2**attempt))
    if last_exc:
        raise last_exc
    raise RuntimeError(f"Unexpected http_get failure for {url}")


def http_get_json(
    url: str, timeout: int = 15, verify_ssl: bool = True, retries: int = 3
) -> Any:
    raw = http_get(url, timeout=timeout, verify_ssl=verify_ssl, retries=retries)
    return json.loads(raw.decode("utf-8", errors="replace"))


def round_num(val: float | None, digits: int = 2) -> float | None:
    if val is None or math.isnan(val) or math.isinf(val):
        return None
    return round(val, digits)


def calc_sma(series: list[float], period: int) -> float | None:
    if len(series) < period:
        return None
    return sum(series[-period:]) / period


def calc_rsi(series: list[float], period: int = 14) -> float | None:
    if len(series) < period + 1:
        return None
    deltas = [series[i] - series[i - 1] for i in range(1, len(series))]
    gains = [max(d, 0.0) for d in deltas]
    losses = [max(-d, 0.0) for d in deltas]
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for i in range(period, len(deltas)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def parse_roc_or_iso_date(text: Any) -> str | None:
    """Parse YYYYMMDD, YYYY-MM-DD, YYYY/MM/DD, or Taiwan ROC YYY/MM/DD into YYYY-MM-DD."""
    if text is None:
        return None
    s = str(text).strip()
    if not s:
        return None
    if len(s) == 8 and s.isdigit():
        try:
            d = dt.date(int(s[:4]), int(s[4:6]), int(s[6:8]))
            return d.isoformat()
        except ValueError:
            return None
    m = re.match(r"^(\d{3,4})[-/.](\d{1,2})[-/.](\d{1,2})", s)
    if m:
        yr = int(m.group(1))
        if yr < 1911:
            yr += 1911
        try:
            return dt.date(yr, int(m.group(2)), int(m.group(3))).isoformat()
        except ValueError:
            return None
    return None


def parse_yahoo_chart_payload(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Parse Yahoo Finance v8 chart JSON into quote + split/dividend-adjusted technicals."""
    result = (payload.get("chart") or {}).get("result")
    if not result:
        return None
    item = result[0]
    meta = item.get("meta") or {}
    indicators = item.get("indicators") or {}
    quote = (indicators.get("quote") or [{}])[0]
    adj_block = (indicators.get("adjclose") or [{}])[0]

    timestamps = item.get("timestamp") or []
    raw_closes = quote.get("close") or []
    raw_adj = adj_block.get("adjclose") or []
    raw_highs = quote.get("high") or []
    raw_lows = quote.get("low") or []

    closes: list[float] = []
    adj_closes: list[float] = []
    valid_ts: list[int] = []
    for idx, c in enumerate(raw_closes):
        if c is None:
            continue
        c_val = float(c)
        if math.isnan(c_val) or math.isinf(c_val):
            continue
        closes.append(c_val)
        if idx < len(timestamps) and timestamps[idx] is not None:
            valid_ts.append(int(timestamps[idx]))
        a_raw = raw_adj[idx] if idx < len(raw_adj) else None
        if a_raw is not None:
            a_val = float(a_raw)
            if not math.isnan(a_val) and not math.isinf(a_val) and a_val > 0:
                adj_closes.append(a_val)
                continue
        adj_closes.append(c_val)

    if len(closes) < 2:
        return None

    gmt_off = meta.get("gmtoffset")
    exch_tz = (
        dt.timezone(dt.timedelta(seconds=int(gmt_off)))
        if gmt_off is not None
        else TZ_TAIPEI
    )

    last_bar_date: dt.date | None = None
    last_date: str | None = None
    if valid_ts:
        last_bar_date = dt.datetime.fromtimestamp(valid_ts[-1], exch_tz).date()
        last_date = last_bar_date.isoformat()

    mkt_ts = meta.get("regularMarketTime")
    mkt_date: dt.date | None = (
        dt.datetime.fromtimestamp(int(mkt_ts), exch_tz).date()
        if mkt_ts is not None
        else None
    )

    raw_price = meta.get("regularMarketPrice")
    price = float(raw_price) if (raw_price is not None and float(raw_price) > 0) else closes[-1]

    # Deterministic prevClose via exchange date comparison (no fragile 0.05% guessing)
    bar_missing_today = bool(mkt_date and last_bar_date and mkt_date > last_bar_date)
    if bar_missing_today:
        prev_close = closes[-1]
        last_date = mkt_date.isoformat()  # type: ignore[union-attr]
    else:
        prev_close = closes[-2]

    # Guard against stale/zero prev_close
    if prev_close <= 0:
        prev_close = closes[-2] if closes[-2] > 0 else price

    change = price - prev_close
    change_pct = (change / prev_close * 100.0) if prev_close else 0.0

    # Use split/dividend-adjusted series for technical MAs, RSI, and multi-day returns
    # when Yahoo provides aligned adjclose on the same scale as current price.
    use_adj = (
        len(adj_closes) == len(closes)
        and closes[-1] > 0
        and abs(adj_closes[-1] - closes[-1]) / closes[-1] < 0.02
    )
    base_series = adj_closes if use_adj else closes
    tech_series = (base_series + [price]) if bar_missing_today else (base_series[:-1] + [price])

    week_base = tech_series[-6] if len(tech_series) >= 6 else tech_series[0]
    week_pct = ((price - week_base) / week_base * 100.0) if week_base else 0.0

    mom_base = tech_series[-22] if len(tech_series) >= 22 else tech_series[0]
    mom_pct = ((price - mom_base) / mom_base * 100.0) if mom_base else 0.0

    valid_highs = [float(h) for h in raw_highs if h is not None and not math.isnan(float(h))]
    valid_lows = [float(lo) for lo in raw_lows if lo is not None and not math.isnan(float(lo))]
    high52w = float(meta.get("fiftyTwoWeekHigh") or (max(valid_highs) if valid_highs else max(closes)))
    low52w = float(meta.get("fiftyTwoWeekLow") or (min(valid_lows) if valid_lows else min(closes)))

    digits = 3 if price < 5 else 2
    return {
        "price": round_num(price, digits),
        "prevClose": round_num(prev_close, digits),
        "change": round_num(change, digits),
        "changePct": round_num(change_pct, 2),
        "weekPct": round_num(week_pct, 2),
        "momPct": round_num(mom_pct, 2),
        "ma5": round_num(calc_sma(tech_series, 5), digits),
        "ma20": round_num(calc_sma(tech_series, 20), digits),
        "ma60": round_num(calc_sma(tech_series, 60), digits),
        "ma120": round_num(calc_sma(tech_series, 120), digits),
        "ma200": round_num(calc_sma(tech_series, 200), digits),
        "ma240": round_num(calc_sma(tech_series, 240), digits),
        "rsi14": round_num(calc_rsi(tech_series, 14), 1),
        "high52w": round_num(high52w, digits),
        "low52w": round_num(low52w, digits),
        "sparkline": [round_num(v, digits) for v in tech_series[-20:]],
        "lastDate": last_date,
        "adjustedTechnicals": use_adj,
    }


def fetch_yahoo_chart(symbol: str, range_str: str = "6mo") -> dict[str, Any] | None:
    encoded = urllib.parse.quote(symbol, safe="")
    for host in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
        url = f"https://{host}/v8/finance/chart/{encoded}?range={range_str}&interval=1d"
        try:
            payload = http_get_json(url, timeout=14, retries=2)
            parsed = parse_yahoo_chart_payload(payload)
            if parsed:
                return parsed
        except Exception as exc:
            print(f"[yahoo] {symbol} via {host} failed: {exc}")
            time.sleep(0.25)
    return None


def parse_tw_number(text: Any) -> float | None:
    if text is None:
        return None
    cleaned = str(text).replace(",", "").replace(" ", "").strip()
    if not cleaned or cleaned in ("--", "-"):
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def fetch_twse_chips() -> dict[str, Any]:
    """Fetch TWSE BFI82U (spot chips), FMTQIK (turnover), and MI_MARGN (margin) with per-table dates."""
    out: dict[str, Any] = {}
    try:
        data = http_get_json("https://www.twse.com.tw/rwd/zh/fund/BFI82U?response=json", timeout=15, retries=3)
        if data.get("stat") == "OK" and data.get("data"):
            foreign = trust = dealer = 0.0
            found_any = False
            for row in data["data"]:
                label = str(row[0]).strip()
                net_val = parse_tw_number(row[3]) if len(row) > 3 else None
                if net_val is None:
                    continue
                if "外資" in label:
                    foreign += net_val
                    found_any = True
                elif "投信" in label:
                    trust += net_val
                    found_any = True
                elif "自營商" in label:
                    dealer += net_val
                    found_any = True
            if found_any:
                out["foreignSpotBillion"] = round(foreign / 1e8, 2)
                out["trustSpotBillion"] = round(trust / 1e8, 2)
                out["dealerSpotBillion"] = round(dealer / 1e8, 2)
                out["totalInstBillion"] = round((foreign + trust + dealer) / 1e8, 2)
                parsed_date = parse_roc_or_iso_date(data.get("date"))
                if parsed_date:
                    out["chipsDate"] = parsed_date
    except Exception as exc:
        print(f"[twse BFI82U] failed: {exc}")

    try:
        data = http_get_json("https://www.twse.com.tw/rwd/zh/afterTrading/FMTQIK?response=json", timeout=15, retries=3)
        if data.get("stat") == "OK" and data.get("data"):
            last_row = data["data"][-1]
            turnover = parse_tw_number(last_row[2]) if len(last_row) > 2 else None
            if turnover and turnover > 0:
                out["volumeBillion"] = round(turnover / 1e8, 2)
                vol_date = parse_roc_or_iso_date(last_row[0]) if last_row else None
                if vol_date:
                    out["volumeDate"] = vol_date
    except Exception as exc:
        print(f"[twse FMTQIK] failed: {exc}")

    try:
        data = http_get_json(
            "https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN?selectType=MS&response=json",
            timeout=15,
            retries=3,
        )
        for tbl in data.get("tables") or []:
            for row in tbl.get("data") or []:
                if row and "融資金額" in str(row[0]):
                    prev_bal = parse_tw_number(row[4]) if len(row) > 4 else None
                    curr_bal = parse_tw_number(row[5]) if len(row) > 5 else None
                    if curr_bal is not None:
                        out["marginBalanceBillion"] = round(curr_bal / 1e5, 2)
                        if prev_bal is not None:
                            out["marginChangeBillion"] = round((curr_bal - prev_bal) / 1e5, 2)
                        m_date = parse_roc_or_iso_date(data.get("date"))
                        if m_date:
                            out["marginDate"] = m_date
                    break
    except Exception as exc:
        print(f"[twse MI_MARGN] failed: {exc}")

    return out


def fetch_taifex_futures() -> dict[str, Any] | None:
    """Fetch TAIFEX foreign TX futures net open interest along with its official report date."""
    url = "https://openapi.taifex.com.tw/v1/MarketDataOfMajorInstitutionalTradersDetailsOfFuturesContractsBytheDate"
    try:
        rows = http_get_json(url, timeout=15, retries=3)
        if not isinstance(rows, list):
            return None
        for row in rows:
            contract = str(
                row.get("ContractCode")
                or row.get("ContractName")
                or row.get("Contract")
                or row.get("商品名稱")
                or ""
            ).strip()
            identity = str(
                row.get("Item")
                or row.get("Identity")
                or row.get("身份別")
                or ""
            ).strip()
            if ("臺股期貨" in contract or "台股期貨" in contract or contract == "TX") and ("外資" in identity):
                raw_net = (
                    row.get("OpenInterest(Net)")
                    or row.get("OpenInterestNetLot")
                    or row.get("NetOpenInterest")
                    or row.get("多空未平倉口數淨額")
                )
                val = parse_tw_number(raw_net)
                if val is not None:
                    fut_date = parse_roc_or_iso_date(
                        row.get("Date") or row.get("日期") or row.get("TradingDate")
                    )
                    return {"net": int(round(val)), "date": fut_date}
    except Exception as exc:
        print(f"[taifex] failed: {exc}")
    return None


# Verified official TWSE non-trading dates fallback (synced with TWSE holidaySchedule API)
TW_FALLBACK_HOLIDAYS: dict[int, set[str]] = {
    2026: {
        "2026-01-01", "2026-02-12", "2026-02-13", "2026-02-15", "2026-02-16",
        "2026-02-17", "2026-02-18", "2026-02-19", "2026-02-20", "2026-02-27",
        "2026-02-28", "2026-04-03", "2026-04-04", "2026-04-05", "2026-04-06",
        "2026-05-01", "2026-06-19", "2026-09-25", "2026-09-28", "2026-10-09",
        "2026-10-10", "2026-10-25", "2026-10-26", "2026-12-25",
    },
    2027: {
        "2027-01-01", "2027-02-02", "2027-02-03", "2027-02-04", "2027-02-05",
        "2027-02-06", "2027-02-07", "2027-02-08", "2027-02-09", "2027-02-10",
        "2027-02-28", "2027-03-01", "2027-04-04", "2027-04-05", "2027-04-06",
        "2027-04-30", "2027-05-01", "2027-06-09", "2027-09-15", "2027-09-28",
        "2027-10-10", "2027-10-11", "2027-10-25", "2027-12-24", "2027-12-25",
        "2027-12-31",
    },
}


def _easter_sunday(year: int) -> dt.date:
    """Anonymous Gregorian algorithm for Easter Sunday (used for NYSE Good Friday)."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return dt.date(year, month, day)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> dt.date:
    first = dt.date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + dt.timedelta(days=offset + (n - 1) * 7)


def _last_weekday(year: int, month: int, weekday: int) -> dt.date:
    next_m = dt.date(year + 1, 1, 1) if month == 12 else dt.date(year, month + 1, 1)
    last = next_m - dt.timedelta(days=1)
    offset = (last.weekday() - weekday) % 7
    return last - dt.timedelta(days=offset)


def _observed_us(d: dt.date) -> dt.date:
    if d.weekday() == 5:  # Saturday -> Friday
        return d - dt.timedelta(days=1)
    if d.weekday() == 6:  # Sunday -> Monday
        return d + dt.timedelta(days=1)
    return d


def us_market_holidays(year: int) -> set[dt.date]:
    """Dynamic NYSE/NASDAQ full-day market closures for any year."""
    hols: set[dt.date] = {
        _observed_us(dt.date(year, 1, 1)),            # New Year's Day
        _nth_weekday(year, 1, 0, 3),                  # MLK Day (3rd Mon Jan)
        _nth_weekday(year, 2, 0, 3),                  # Presidents' Day (3rd Mon Feb)
        _easter_sunday(year) - dt.timedelta(days=2),  # Good Friday
        _last_weekday(year, 5, 0),                    # Memorial Day (last Mon May)
        _observed_us(dt.date(year, 6, 19)),           # Juneteenth
        _observed_us(dt.date(year, 7, 4)),            # Independence Day
        _nth_weekday(year, 9, 0, 1),                  # Labor Day (1st Mon Sep)
        _nth_weekday(year, 11, 3, 4),                 # Thanksgiving (4th Thu Nov)
        _observed_us(dt.date(year, 12, 25)),          # Christmas Day
    }
    next_ny = _observed_us(dt.date(year + 1, 1, 1))
    if next_ny.year == year:
        hols.add(next_ny)
    return hols


def fetch_twse_holidays(
    year: int, cache: dict[str, list[str]] | None = None
) -> set[dt.date]:
    """Fetch official TWSE non-trading dates for `year`, with persistent cache & verified fallback."""
    out: set[dt.date] = set()
    url = f"https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule?date={year}0101&response=json"
    try:
        j = http_get_json(url, timeout=12, retries=2)
        if str(j.get("stat", "")).lower() == "ok" and j.get("data"):
            for row in j["data"]:
                if not row or len(row) < 2:
                    continue
                d_str = parse_roc_or_iso_date(row[0])
                label = str(row[1]).strip()
                if not d_str or "開始交易" in label or "最後交易" in label:
                    continue
                try:
                    out.add(dt.date.fromisoformat(d_str))
                except ValueError:
                    continue
            if out and cache is not None:
                cache[str(year)] = sorted(d.isoformat() for d in out)
    except Exception as exc:
        print(f"[twse holidays {year}] fallback ({exc})")

    if not out and cache and cache.get(str(year)):
        for d_str in cache[str(year)]:
            try:
                out.add(dt.date.fromisoformat(d_str))
            except ValueError:
                continue

    if not out:
        for d_str in TW_FALLBACK_HOLIDAYS.get(year, set()):
            out.add(dt.date.fromisoformat(d_str))
        if year not in TW_FALLBACK_HOLIDAYS:
            for m, d_day in ((1, 1), (2, 28), (4, 4), (4, 5), (5, 1), (9, 28), (10, 10), (10, 25), (12, 25)):
                out.add(dt.date(year, m, d_day))
    return out


def is_trading_day(d: dt.date, holidays: set[dt.date]) -> bool:
    return d.weekday() < 5 and (d not in holidays)


def latest_expected_trading_day(market: str, now_tw: dt.datetime, holidays: set[dt.date]) -> dt.date:
    """
    Determine the latest trading day whose closing quote should already be available,
    accounting for exchange hours, weekends, and official TW/US market holidays.
    """
    if market == "TW":
        # TWSE closes 13:30 Taipei; allow settlement buffer until 15:00 Taipei (aligned with 15:25 cron)
        cand = now_tw.date() if now_tw.hour >= 15 else (now_tw.date() - dt.timedelta(days=1))
    else:
        # NYSE closes 16:00 ET (~04:00-05:00 Taipei next day); buffer until 06:00 Taipei
        cand = (now_tw.date() - dt.timedelta(days=1)) if now_tw.hour >= 6 else (now_tw.date() - dt.timedelta(days=2))
    while not is_trading_day(cand, holidays):
        cand -= dt.timedelta(days=1)
    return cand


def count_missed_trading_days(
    last_quote_iso: str | None, expected: dt.date, holidays: set[dt.date]
) -> int:
    """Count strictly missed market trading days between last_quote_iso and expected."""
    if not last_quote_iso:
        return 99
    try:
        last_d = dt.date.fromisoformat(str(last_quote_iso)[:10])
    except ValueError:
        return 99
    if last_d >= expected:
        return 0
    missed = 0
    cur = last_d + dt.timedelta(days=1)
    while cur <= expected:
        if is_trading_day(cur, holidays):
            missed += 1
        cur += dt.timedelta(days=1)
    return missed


def _is_last_trading_day_of_week(d: dt.date, holidays: set[dt.date]) -> bool:
    if not is_trading_day(d, holidays):
        return False
    for delta in range(1, 5 - d.weekday()):
        if is_trading_day(d + dt.timedelta(days=delta), holidays):
            return False
    return True


def is_tw_weekly_confirm_day(now_tw: dt.datetime, tw_holidays: set[dt.date]) -> bool:
    """
    True when today is the final Taiwan trading day of the ISO week (normally Friday,
    or Thursday/Wednesday if Friday is a TW holiday) AND past TWSE market close (>=14:00 Taipei).
    """
    return now_tw.hour >= 14 and _is_last_trading_day_of_week(now_tw.date(), tw_holidays)


def is_us_weekly_confirm_window(now_tw: dt.datetime, us_holidays: set[dt.date]) -> bool:
    """
    True on the Taipei morning (>=06:00) immediately following the final US trading day
    of the ISO week (normally Saturday 06:30 Taipei after US Friday close, or Friday morning
    after US Thursday close when Good Friday is a US holiday).
    """
    if now_tw.hour < 6:
        return False
    prev_day = now_tw.date() - dt.timedelta(days=1)
    return _is_last_trading_day_of_week(prev_day, us_holidays)


def evaluate_data_health(
    data: dict[str, Any],
    yahoo_ok: int,
    yahoo_total: int,
    twse_ok: bool,
    taifex_ok: bool,
    now_tw: dt.datetime,
    tw_holidays: set[dt.date],
    us_holidays: set[dt.date],
) -> dict[str, Any]:
    """
    Holiday-aware Data Health & Circuit Breaker evaluator (V3.2):
      - Checks core TW/US indices, FX, TWSE chips, TAIFEX futures, AND every tracked stock.
      - Correctly reports US calendar holiday status (fixing always-False bug).
      - Detects single-day corporate-action / split / bad-tick anomalies (>40% on non-leveraged).
    """
    idx_map = {i.get("symbol"): i for i in data.get("indices", [])}
    twii = idx_map.get("^TWII") or {}
    spx = idx_map.get("^GSPC") or {}
    tnx = idx_map.get("^TNX") or {}

    tw_expected = latest_expected_trading_day("TW", now_tw, tw_holidays)
    us_expected = latest_expected_trading_day("US", now_tw, us_holidays)

    # Check actual US calendar day corresponding to this Taipei timestamp (NOT us_expected)
    us_cal_date = (
        (now_tw.date() - dt.timedelta(days=1))
        if now_tw.hour >= 6
        else (now_tw.date() - dt.timedelta(days=2))
    )
    us_cal_is_holiday = not is_trading_day(us_cal_date, us_holidays)

    tw_section = data.get("taiwan") or {}
    tw_last = twii.get("lastDate") or tw_section.get("indexDate") or tw_section.get("date")
    us_last = spx.get("lastDate")
    chips_last = tw_section.get("chipsDate") or tw_section.get("date")
    fut_last = tw_section.get("futuresDate") or chips_last

    tw_missed = count_missed_trading_days(tw_last, tw_expected, tw_holidays)
    us_missed = count_missed_trading_days(us_last, us_expected, us_holidays)
    chips_missed = count_missed_trading_days(chips_last, tw_expected, tw_holidays)
    chips_stale_vs_index = bool(tw_last and chips_last and str(chips_last) < str(tw_last))

    issues: list[str] = []
    severe = False

    yahoo_ratio = (yahoo_ok / yahoo_total) if yahoo_total > 0 else 0.0
    if yahoo_ratio < 0.5:
        severe = True
        issues.append(f"Yahoo 行情成功率過低（{yahoo_ok}/{yahoo_total}）")
    elif yahoo_ok < yahoo_total:
        issues.append(f"Yahoo 部分標的抓取失敗（{yahoo_ok}/{yahoo_total}）")

    for sym_chk, obj_chk in (("^TWII", twii), ("^GSPC", spx), ("^TNX", tnx)):
        if float(obj_chk.get("price") or 0) <= 0:
            severe = True
            issues.append(f"核心指標 {sym_chk} 報價異常（<= 0）")

    if tw_missed >= 3:
        severe = True
        issues.append(
            f"台股報價已落後 {tw_missed} 個台灣交易日（最後日期 {tw_last or '未知'}，應有 {tw_expected.isoformat()}）"
        )
    elif tw_missed >= 1:
        issues.append(f"台股報價延遲 {tw_missed} 個台灣交易日（最後 {tw_last or '--'}）")

    if us_missed >= 3:
        severe = True
        issues.append(
            f"美股報價已落後 {us_missed} 個美國交易日（最後日期 {us_last or '未知'}，應有 {us_expected.isoformat()}）"
        )
    elif us_missed >= 1:
        issues.append(f"美股報價延遲 {us_missed} 個美國交易日（最後 {us_last or '--'}）")

    # Per-stock staleness & split/bad-tick anomaly audit
    stale_stocks: list[dict[str, Any]] = []
    anomaly_stocks: list[dict[str, Any]] = []
    for stk in data.get("stocks", []):
        sym = stk.get("symbol", "")
        cur = stk.get("currency", "")
        s_last = stk.get("lastDate")
        if cur == "TWD":
            s_missed = count_missed_trading_days(s_last, tw_expected, tw_holidays)
            thresh = 3
        elif cur == "USD" and not sym.endswith(".L"):
            s_missed = count_missed_trading_days(s_last, us_expected, us_holidays)
            thresh = 3
        else:
            # HKEX (.HK) and LSE (.L) have distinct local holidays; allow 4 weekdays before flagging
            ref_d = min(tw_expected, us_expected)
            s_missed = count_missed_trading_days(s_last, ref_d, set())
            thresh = 4
        if s_last and s_missed >= thresh:
            stale_stocks.append({"symbol": sym, "lastDate": s_last, "missedDays": s_missed})

        is_lev = "槓桿" in str(stk.get("market", ""))
        chg_pct = abs(float(stk.get("changePct") or 0))
        if (not is_lev) and chg_pct >= 40.0:
            anomaly_stocks.append({"symbol": sym, "changePct": stk.get("changePct")})

    if stale_stocks:
        syms = "、".join(x["symbol"] for x in stale_stocks[:5])
        issues.append(f"個別標的報價停更逾 3 日：{syms}")
    if anomaly_stocks:
        syms = "、".join(f"{x['symbol']}({x['changePct']:+.1f}%)" for x in anomaly_stocks[:4])
        issues.append(f"偵測疑似除權息／分割／報價異常：{syms}")

    if chips_missed >= 3 and not twse_ok:
        issues.append(f"TWSE 法人籌碼已落後 {chips_missed} 個台灣交易日（最後 {chips_last or '--'}）")
    elif not twse_ok:
        issues.append("TWSE 盤後籌碼暫用上期快取")
    elif chips_stale_vs_index:
        issues.append(f"TWSE 籌碼（{chips_last}）尚未同步至最新指數日（{tw_last}），盤勢評分已自動隔離舊籌碼")

    if not taifex_ok:
        issues.append("TAIFEX 期貨未平倉暫用上期快取")

    if severe:
        status = "circuit_breaker"
        label = "資料異常熔斷（已凍結買賣推播與狀態）"
    elif issues:
        status = "degraded"
        label = "部分來源延遲（已啟動快取保護）"
    else:
        status = "healthy"
        label = "資料正常（台／美假日校正）"

    return {
        "status": status,
        "label": label,
        "checkedAtTaipei": now_tw.strftime("%Y/%m/%d %H:%M 台北時間"),
        "holidayAware": True,
        "signalsFrozen": severe,
        "tw": {
            "lastDate": tw_last,
            "expectedDate": tw_expected.isoformat(),
            "missedTradingDays": tw_missed,
            "isTodayHoliday": not is_trading_day(now_tw.date(), tw_holidays),
        },
        "us": {
            "lastDate": us_last,
            "expectedDate": us_expected.isoformat(),
            "missedTradingDays": us_missed,
            "isTodayHoliday": us_cal_is_holiday,
        },
        "chipsDate": chips_last,
        "futuresDate": fut_last,
        "chipsStaleVsIndex": chips_stale_vs_index,
        "chipsMissedTradingDays": chips_missed,
        "staleStocks": stale_stocks,
        "anomalyStocks": anomaly_stocks,
        "issues": issues,
    }


def parse_rss_pubdate_taipei(pub_raw: str) -> dt.datetime | None:
    """Convert RFC-2822 RSS pubDate (usually GMT/UTC) accurately into Asia/Taipei."""
    if not pub_raw:
        return None
    try:
        parsed = email.utils.parsedate_to_datetime(pub_raw)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(TZ_TAIPEI)
    except Exception:
        return None


def fetch_google_news(now_tw: dt.datetime | None = None) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """Return (dashboard_news, catalyst_scan_news) with Taipei timestamps & 48h freshness filter."""
    now_ref = now_tw or dt.datetime.now(TZ_TAIPEI)
    queries = [
        ("台股", "台股 OR 台積電 OR 聯發科 OR 外資台指期 when:2d", 4, True),
        ("美股", "費城半導體 OR 輝達 OR Alphabet OR 美債殖利率 when:2d", 4, True),
        ("個股", "聯發科 OR 台燿 OR 國巨 OR 潤泰新 OR 和潤 OR 美光 when:2d", 6, False),
        ("總經", "聯準會 FOMC OR 美國非農 OR 美國CPI OR 台灣央行 OR 日本央行 when:2d", 5, False),
    ]
    seen_titles: set[str] = set()
    dashboard_items: list[dict[str, str]] = []
    catalyst_items: list[dict[str, str]] = []

    for tag, q, limit, include_dash in queries:
        encoded = urllib.parse.quote(q)
        url = f"https://news.google.com/rss/search?q={encoded}&hl=zh-TW&gl=TW&ceid=TW:zh-Hant"
        try:
            raw = http_get(url, timeout=12, retries=2)
            root = ET.fromstring(raw)
            count = 0
            for item in root.findall("./channel/item"):
                title_raw = (item.findtext("title") or "").strip()
                link = (item.findtext("link") or "").strip()
                pub_raw = (item.findtext("pubDate") or "").strip()
                source_el = item.find("source")
                source = (source_el.text or "").strip() if source_el is not None else "財經新聞"
                title = re.sub(r"\s+-\s+[^-]+$", "", title_raw).strip()
                if not title or title in seen_titles:
                    continue
                if link and not link.startswith(("https://", "http://")):
                    link = ""

                parsed_tw = parse_rss_pubdate_taipei(pub_raw)
                age_hours: float | None = None
                pub_str = ""
                pub_iso = ""
                if parsed_tw is not None:
                    age_hours = (now_ref - parsed_tw).total_seconds() / 3600.0
                    # Reject stale news (>72h for dashboard, >48h for catalyst scan)
                    if age_hours > 72.0:
                        continue
                    pub_str = parsed_tw.strftime("%m/%d %H:%M")
                    pub_iso = parsed_tw.strftime("%Y-%m-%d")
                else:
                    pub_str = pub_raw[:16]

                seen_titles.add(title)
                entry = {
                    "title": title,
                    "source": source or "財經快訊",
                    "published": pub_str or "最新",
                    "pubDate": pub_iso,
                    "tag": tag,
                    "link": link,
                }
                if include_dash:
                    dashboard_items.append(
                        {k: v for k, v in entry.items() if k != "pubDate"}
                    )
                if age_hours is None or age_hours <= 48.0:
                    catalyst_items.append(entry)
                count += 1
                if count >= limit:
                    break
        except Exception as exc:
            print(f"[news {tag}] failed: {exc}")
    return dashboard_items, catalyst_items


def ensure_rolling_events(data: dict[str, Any], now_tw: dt.datetime) -> None:
    """
    Keep data['events'] alive automatically beyond static hand-written schedules:
      - Prune events older than 14 days.
      - Auto-populate recurring TW monthly revenue (10th), TW futures settlement (3rd Wed),
        and US Quadruple Witching (3rd Fri of Mar/Jun/Sep/Dec) over the next 60 days if missing.
    """
    today = now_tw.date()
    existing = []
    seen_keys: set[tuple[str, str]] = set()
    for ev in data.get("events") or []:
        ev_date = ev.get("date")
        if not ev_date:
            continue
        try:
            d_ev = dt.date.fromisoformat(ev_date)
        except ValueError:
            continue
        if (today - d_ev).days > 14:
            continue
        existing.append(ev)
        seen_keys.add((ev_date, str(ev.get("market", ""))))

    # Scan current month + next 2 months (covers >= 60 days)
    months_to_check: list[tuple[int, int]] = []
    y, m = today.year, today.month
    for _ in range(3):
        months_to_check.append((y, m))
        m += 1
        if m > 12:
            m = 1
            y += 1

    wd_names = ("一", "二", "三", "四", "五", "六", "日")

    def add_if_missing(
        d: dt.date,
        market: str,
        market_label: str,
        impact: str,
        title: str,
        time_tp: str,
        summary: str,
        tag_hint: str,
    ) -> None:
        if d < today or (d - today).days > 60:
            return
        iso = d.isoformat()
        # Avoid duplicate if a richer manual event already covers this date & topic
        for ev in existing:
            if ev.get("date") == iso and (tag_hint in str(ev.get("title", ""))):
                return
        if (iso, f"{market}:{tag_hint}") in seen_keys:
            return
        seen_keys.add((iso, f"{market}:{tag_hint}"))
        existing.append(
            {
                "date": iso,
                "dateLabel": f"{d.month:02d}/{d.day:02d} ({wd_names[d.weekday()]})",
                "timeTaipei": time_tp,
                "market": market,
                "marketLabel": market_label,
                "impact": impact,
                "title": title,
                "summary": summary,
            }
        )

    for yr, mo in months_to_check:
        # 1) TW Monthly Revenue deadline (10th of month; if weekend, next Monday)
        rev_d = dt.date(yr, mo, 10)
        while rev_d.weekday() >= 5:
            rev_d += dt.timedelta(days=1)
        prev_mo = 12 if mo == 1 else mo - 1
        add_if_missing(
            rev_d,
            "TW",
            "台股・營收",
            "high",
            f"台股 {prev_mo} 月上市櫃營收公布截止",
            "台股盤後",
            "檢視 AI 供應鏈、半導體與營建股月營收年增動能是否延續，防範財報／營收不如預期波動。",
            "營收",
        )

        # 2) TW Index Futures & Options Monthly Settlement (3rd Wednesday)
        tx_settle = _nth_weekday(yr, mo, 2, 3)
        add_if_missing(
            tx_settle,
            "TW",
            "台股・籌碼",
            "high",
            f"{mo} 月台指期＆選擇權結算日",
            "13:30 台北時間",
            "外資台指期未平倉部位換倉與結算日，留意尾盤權值股波動放大與軋空／壓低結算效應。",
            "台指期",
        )

        # 3) US Quadruple Witching (3rd Friday of Mar/Jun/Sep/Dec)
        if mo in (3, 6, 9, 12):
            qw = _nth_weekday(yr, mo, 4, 3)
            q_num = mo // 3
            add_if_missing(
                qw,
                "US",
                "美股・結算",
                "medium",
                f"美股 Q{q_num} 四巫日（期貨與選擇權季度結算）",
                "美股盤中至收盤",
                "美國股指期貨、個股選擇權等衍生性商品季度同步到期，常伴隨巨額換倉量能與尾盤震盪。",
                "四巫日",
            )

    existing.sort(key=lambda x: str(x.get("date", "")))
    data["events"] = existing


def evaluate_stock_signals(
    data: dict[str, Any], anomaly_symbols: set[str] | None = None
) -> None:
    """
    Dynamically compute each stock's live 7-tier signalKey/score/label from live quotes.
    Uses explicit structured triggers (`aboveSignal` / `belowSignal`) instead of brittle
    Chinese substring matching, and skips price-trigger flips on suspected split/bad-tick anomalies.
    """
    anomalies = anomaly_symbols or set()
    for stk in data.get("stocks", []):
        strat = stk.get("strategy")
        if not isinstance(strat, dict):
            continue
        sym = stk.get("symbol", "")
        base = strat.get("baseSignal") or "hold_wait"
        price = float(stk.get("price") or 0)
        ma20 = float(stk.get("ma20") or 0)
        rsi = stk.get("rsi14")
        rsi_val = float(rsi) if rsi is not None else 50.0
        ma20_gap = ((price - ma20) / ma20 * 100.0) if (price and ma20) else 0.0
        triggers = strat.get("alertTriggers") or {}
        above = triggers.get("above")
        below = triggers.get("below")
        above_sig = triggers.get("aboveSignal")
        below_sig = triggers.get("belowSignal")
        above_req_rsi = triggers.get("aboveRequireRsi")

        sig = base
        if sym not in anomalies and price > 0:
            if above is not None and price >= float(above):
                if above_sig in SIGNAL_META:
                    if above_req_rsi is None or rsi_val >= float(above_req_rsi):
                        sig = above_sig
                elif base == "buy" and rsi_val >= 68.0:
                    sig = "hold_bull"
                elif base == "hold_bull":
                    if "調節" in str(triggers.get("aboveMsg", "")) or "換股" in str(triggers.get("aboveMsg", "")):
                        sig = "trim_bounce"
                    else:
                        sig = "buy"
                elif base == "hold_wait":
                    sig = "trim_bounce"
                elif base == "trim_bounce":
                    sig = "sell"
                elif base == "sell":
                    sig = "strong_sell"
            elif below is not None and price <= float(below):
                if below_sig in SIGNAL_META:
                    sig = below_sig
                elif base == "buy":
                    sig = "strong_buy"
                elif base == "hold_bull":
                    sig = "buy"
                elif base in ("trim_bounce", "sell") and "升級強烈賣出" in str(triggers.get("belowMsg", "")):
                    sig = "strong_sell"
            elif base == "buy" and rsi_val <= 30.0 and ma20_gap <= -8.0:
                sig = "strong_buy"

        meta = SIGNAL_META.get(sig, SIGNAL_META["hold_wait"])
        strat["signalKey"] = sig
        strat["signalScore"] = meta["score"]
        strat["signalLabel"] = meta["label"]
        strat["signalTone"] = meta["tone"]


def build_daily_signals(
    data: dict[str, Any],
    prev_state: dict[str, Any] | None = None,
    is_weekly_confirm: bool = False,
    data_health: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    V3.2 Core-Floor Market Signal Engine:
      1. Core-Floor 45%–100% equity bands (85%–100% above MA240) to avoid bull-market cash drag.
      2. Multi-timeframe trend structure (MA20/MA60/MA200/MA240) + ±1% MA240 hysteresis anchored
         strictly on weekly-confirmed regime (no mid-week hysteresis pollution).
      3. Relative 10Y Treasury 120-day MA rate-shock (bps) + turnover-normalized chips scoring
         + stale-chips isolation (never mixes stale prior-day chips into today's index rating).
      4. Exposes both Confirmed Weekly Regime and Daily Preview + explicit effectiveScore.
    """
    prev_state = prev_state or {}
    health = data_health or data.get("dataHealth") or {}
    idx_map = {i.get("symbol"): i for i in data.get("indices", [])}
    twii = idx_map.get("^TWII") or {}
    sox = idx_map.get("^SOX") or {}
    ixic = idx_map.get("^IXIC") or {}
    spx = idx_map.get("^GSPC") or {}
    tnx = idx_map.get("^TNX") or {}
    fx = data.get("fx") or {}
    tw = data.get("taiwan") or {}
    chips = tw.get("chips") or {}
    lv = tw.get("keyLevels") or {}

    tw_p = float(twii.get("price") or 0)
    tw_ma5 = float(twii.get("ma5") or 0)
    tw_ma20 = float(twii.get("ma20") or 0)
    tw_ma60 = float(twii.get("ma60") or 0)
    tw_ma240 = float(twii.get("ma240") or lv.get("annualMa") or 0)
    tw_rsi = float(twii.get("rsi14") or 50.0)
    tw_chg = float(twii.get("changePct") or 0)
    tw_wk = float(twii.get("weekPct") or 0)
    tw_vol = float(tw.get("volumeBillion") or 0)

    sox_chg = float(sox.get("changePct") or 0)
    ixic_chg = float(ixic.get("changePct") or 0)
    spx_chg = float(spx.get("changePct") or 0)
    sox_p = float(sox.get("price") or 0)
    sox_ma20 = float(sox.get("ma20") or 0)
    sox_ma60 = float(sox.get("ma60") or 0)
    sox_ma200 = float(sox.get("ma200") or 0)
    spx_p = float(spx.get("price") or 0)
    spx_ma20 = float(spx.get("ma20") or 0)
    spx_ma60 = float(spx.get("ma60") or 0)
    spx_ma200 = float(spx.get("ma200") or 0)

    f_spot = float(chips.get("foreignSpotBillion") or 0)
    t_spot = float(chips.get("trustSpotBillion") or 0)
    d_spot = float(chips.get("dealerSpotBillion") or 0)
    f_fut = int(chips.get("foreignFuturesNet") or 0)
    m_chg = float(chips.get("marginChangeBillion") or 0)
    chips_stale = bool(health.get("chipsStaleVsIndex"))
    chips_date = tw.get("chipsDate") or tw.get("date")
    index_date = tw.get("indexDate") or twii.get("lastDate") or tw.get("date")

    tnx_p = float(tnx.get("price") or 0)
    tnx_ma120 = float(tnx.get("ma120") or 0)
    tnx_shock_bps = round((tnx_p - tnx_ma120) * 100.0) if (tnx_p and tnx_ma120) else None
    usd_twd = float(fx.get("USD_TWD") or 0)
    usd_jpy = float(fx.get("USD_JPY") or 0)

    # --- 4-Dimension Sub-Scores (-2 to +2) ---
    # 1) Taiwan Technicals (Trend-First with +/-1.0% MA240 Hysteresis anchored on Weekly Confirmed state)
    prev_above_240 = prev_state.get("lastTwAboveMa240")
    if tw_p and tw_ma240:
        if prev_above_240 is True:
            tw_above_240 = tw_p >= tw_ma240 * 0.99
        elif prev_above_240 is False:
            tw_above_240 = (tw_p >= tw_ma240 * 1.01) or (is_weekly_confirm and tw_p >= tw_ma240)
        else:
            tw_above_240 = tw_p >= tw_ma240
    else:
        tw_above_240 = True

    if tw_above_240 and tw_ma60 and tw_p >= tw_ma60:
        tech_score = 2
        tech_status = "年線季線之上・多頭格局"
        tech_tone = "buy"
    elif tw_above_240:
        tech_score = 1
        tech_status = "守穩年線・多頭整理"
        tech_tone = "hold-bull"
    elif tw_p and tw_ma20 and tw_p >= tw_ma20:
        tech_score = 0
        tech_status = "年線下方站回月線修復"
        tech_tone = "wait"
    elif tw_p and tw_ma240 and tw_p >= tw_ma240 * 0.94:
        tech_score = -1
        tech_status = "年線下方弱勢整理"
        tech_tone = "trim"
    else:
        tech_score = -2
        tech_status = "有效跌破年線偏空"
        tech_tone = "strong-sell"

    # 2) Taiwan Institutional Chips (turnover-normalized to eliminate scale drift at high index levels)
    f_spot_pct = (f_spot / tw_vol * 100.0) if tw_vol > 0 else 0.0
    strong_buy_flow = (f_spot >= 80 and f_spot_pct >= 2.0) or (f_spot >= 200)
    strong_sell_flow = (f_spot <= -150 and f_spot_pct <= -2.5) or (f_spot <= -300)

    if strong_buy_flow and f_fut > -25000:
        chips_score = 2
        chips_status = "外資現期同步回補"
        chips_tone = "buy"
    elif f_spot >= 0 and t_spot >= 0:
        chips_score = 1
        chips_status = "內外資同步偏多"
        chips_tone = "hold-bull"
    elif strong_sell_flow and f_fut <= -50000:
        chips_score = -2
        chips_status = "外資現期雙空警戒"
        chips_tone = "strong-sell"
    elif f_spot < 0 and f_fut <= -50000 and t_spot > 0:
        chips_score = -1
        chips_status = "外資偏空・投信護盤"
        chips_tone = "trim"
    else:
        chips_score = 0
        chips_status = "土洋對作・籌碼換手"
        chips_tone = "wait"

    if chips_stale:
        chips_status = f"{chips_status}（前日 {chips_date} 籌碼）"

    # 3) US Market Trend (Multi-timeframe MA200/MA60/MA20)
    spx_above_200 = bool(spx_p and spx_ma200 and spx_p >= spx_ma200)
    sox_strong = bool(
        (sox_p and sox_ma60 and sox_p >= sox_ma60)
        or (sox_p and sox_ma20 and sox_p >= sox_ma20)
    )
    if spx_ma200:
        if spx_above_200 and spx_ma60 and spx_p >= spx_ma60 and sox_strong:
            us_score = 2
            us_status = "美股站穩年季線・費半強勢"
            us_tone = "buy"
        elif spx_above_200:
            us_score = 1
            us_status = "美股年線之上・多頭整理"
            us_tone = "hold-bull"
        elif spx_ma20 and spx_p >= spx_ma20:
            us_score = 0
            us_status = "美股年線下反彈修復"
            us_tone = "wait"
        elif sox_ma200 and sox_p < sox_ma200 and spx_ma60 and spx_p < spx_ma60:
            us_score = -2
            us_status = "美股費半同步跌破年線"
            us_tone = "strong-sell"
        else:
            us_score = -1
            us_status = "美股跌破年線偏弱"
            us_tone = "trim"
    else:
        if spx_ma20 and spx_p >= spx_ma20 and sox_strong:
            us_score = 1
            us_status = "美股站上月線偏多"
            us_tone = "hold-bull"
        else:
            us_score = 0
            us_status = "美股區間整理"
            us_tone = "wait"

    # 4) Macro & Relative Rate-Shock (10Y Treasury vs its own 120-day MA)
    if tnx_shock_bps is not None:
        if tnx_shock_bps >= 80:
            macro_score = -2
            macro_status = f"美債 {tnx_p:.2f}%（高於半年線 +{tnx_shock_bps} bps 衝擊）"
            macro_tone = "sell"
        elif tnx_shock_bps >= 40:
            macro_score = -1
            macro_status = f"美債 {tnx_p:.2f}%（高於半年線 +{tnx_shock_bps} bps 偏壓）"
            macro_tone = "trim"
        elif tnx_shock_bps <= -40:
            macro_score = 1
            macro_status = f"美債 {tnx_p:.2f}%（低於半年線 {tnx_shock_bps} bps 寬鬆）"
            macro_tone = "buy"
        else:
            macro_score = 0
            macro_status = f"美債 {tnx_p:.2f}%（相對半年線 {tnx_shock_bps:+d} bps 鈍化）"
            macro_tone = "wait"
    else:
        macro_score = -1 if tnx_p >= 5.25 else 0
        macro_status = f"美債 {tnx_p:.2f}% 觀察中"
        macro_tone = "trim" if macro_score < 0 else "wait"

    # Composite TW Market 7-Tier Signal with V3.2 Core-Floor Regime Guard
    # If chips are stale vs index date, isolate them (0 contribution) so yesterday's chips don't distort today.
    trend_sum = tech_score + us_score + macro_score
    raw_sum = tech_score + us_score + macro_score + chips_score
    chips_effective = 0 if chips_stale else (1 if chips_score >= 2 else (-1 if chips_score <= -2 else 0))
    effective_score = trend_sum + chips_effective
    chips_weight_note = (
        f"籌碼為前日({chips_date})資料，本次評分自動隔離(0x)"
        if chips_stale
        else f"籌碼採極端折半加權({chips_effective:+d})"
    )

    if tw_above_240 or not tw_ma240:
        if effective_score >= 4:
            tw_sig_key = "strong_buy"
            eq_pct = "95%–100%"
            mkt_badge = "多頭共振・核心滿倉"
            mkt_tone = "core"
            mkt_stance = "台美雙線站穩年線與季線且無利率急升衝擊；核心市值 ETF 維持高水位滿倉與紀律定期定額，只汰換弱勢個股與清零槓桿。"
        elif effective_score >= 2:
            tw_sig_key = "buy"
            eq_pct = "90%–100%"
            mkt_badge = "年線多頭・紀律滿倉"
            mkt_tone = "core"
            mkt_stance = "長線年線多頭結構完整，維持 90% 以上核心底倉不輕易因短線雜訊減碼；持續定期定額核心 ETF，逢高順勢清理弱勢與 2 倍槓桿部位。"
        elif effective_score >= 0:
            tw_sig_key = "hold_bull"
            eq_pct = "85%–95%"
            mkt_badge = "年線之上・續抱核心"
            mkt_tone = "core"
            mkt_stance = "加權守在年線之上但伴隨籌碼或利率逆風；核心持股抱牢不亂砍、不中斷定期定額，優先把弱勢個股與槓桿換成核心部位。"
        else:
            tw_sig_key = "hold_wait"
            eq_pct = "75%–85%"
            mkt_badge = "年線保衛戰・高檔觀望"
            mkt_tone = "watch"
            mkt_stance = "尚在年線之上但短線逆風升高；嚴禁追高與加槓桿，保留部分現金彈性，等待週線收盤確認是否有效守穩年線。"
    else:
        if tw_rsi <= 30.0:
            tw_sig_key = "hold_wait"
            eq_pct = "75%–85%"
            mkt_badge = "恐慌超賣・拒殺低接核心"
            mkt_tone = "watch"
            mkt_stance = f"跌破年線但 RSI(14)={tw_rsi:.1f} 已入恐慌極端區；避免殺在恐慌谷底，維持底倉與核心定期定額，靜待止跌反彈。"
        elif effective_score >= 1:
            tw_sig_key = "hold_wait"
            eq_pct = "75%–85%"
            mkt_badge = "年線下築底・觀望不殺低"
            mkt_tone = "watch"
            mkt_stance = "加權仍在年線下方拉鋸但美股或短線均線提供支撐；核心定期定額照常扣款，反彈優先處理弱勢股與槓桿，不盲目追價。"
        elif effective_score >= -1:
            tw_sig_key = "trim_bounce"
            eq_pct = "65%–75%"
            mkt_badge = "年線下方・逢彈減碼"
            mkt_tone = "watch"
            mkt_stance = "週線確認落於年線下方，利用反彈逐步將非核心弱勢股與高波動部位降檔至 65%–75%，拉高現金防禦力。"
        elif effective_score >= -3:
            tw_sig_key = "sell"
            eq_pct = "55%–65%"
            mkt_badge = "空頭趨勢・守核心降倉"
            mkt_tone = "trim"
            mkt_stance = "台美技術面轉空且籌碼偏弱，將總持股水位降至 55%–65% 核心底倉、清零槓桿，保留現金等待重新站回年線或 RSI 落入 30 以下恐慌區。"
        else:
            tw_sig_key = "strong_sell"
            eq_pct = "45%–55%"
            mkt_badge = "系統空頭・底倉防禦"
            mkt_tone = "trim"
            mkt_stance = "跌破年線疊加美股破位與利率急升衝擊；果斷出清衛星與槓桿、僅留 45%–55% 長線核心底倉與大量現金。"

    tw_meta = SIGNAL_META[tw_sig_key]

    # US Market 7-Tier Signal (Trend-First Core-Floor)
    if us_score >= 2 and macro_score >= 0:
        us_sig_key = "strong_buy"
        us_eq_pct = "95%–100%"
    elif us_score >= 2:
        us_sig_key = "buy"
        us_eq_pct = "90%–100%"
    elif us_score >= 1:
        us_sig_key = "hold_bull"
        us_eq_pct = "85%–95%"
    elif us_score == 0:
        us_sig_key = "hold_wait"
        us_eq_pct = "65%–75%"
    elif us_score == -1:
        us_sig_key = "trim_bounce" if macro_score >= 0 else "sell"
        us_eq_pct = "55%–65%" if macro_score >= 0 else "45%–55%"
    else:
        us_sig_key = "sell" if macro_score >= 0 else "strong_sell"
        us_eq_pct = "50%–60%" if macro_score >= 0 else "45%–55%"
    us_meta = SIGNAL_META[us_sig_key]

    # Weekly-Confirmed Regime vs Daily Preview
    confirmed_tw_key = (
        tw_sig_key
        if (is_weekly_confirm or not prev_state.get("lastConfirmedMarketSignal"))
        else str(prev_state["lastConfirmedMarketSignal"])
    )
    confirmed_tw_meta = SIGNAL_META.get(confirmed_tw_key, tw_meta)
    confirmed_us_key = (
        us_sig_key
        if (is_weekly_confirm or not prev_state.get("lastConfirmedUsMarketSignal"))
        else str(prev_state["lastConfirmedUsMarketSignal"])
    )
    confirmed_us_meta = SIGNAL_META.get(confirmed_us_key, us_meta)

    tw_gap_20 = ((tw_p - tw_ma20) / tw_ma20 * 100.0) if (tw_p and tw_ma20) else 0.0
    tw_gap_240 = ((tw_p - tw_ma240) / tw_ma240 * 100.0) if (tw_p and tw_ma240) else 0.0
    tw_line = (
        f"加權收 {tw_p:,.0f}（{index_date or '--'}｜日 {tw_chg:+.2f}%、週 {tw_wk:+.2f}%），"
        f"{'站上' if tw_p >= tw_ma5 else '跌破'} 5MA({tw_ma5:,.0f})、距月線 {tw_gap_20:+.1f}%、距年線 {tw_gap_240:+.1f}%，"
        f"RSI(14)={tw_rsi:.1f}。"
    )
    spx_gap_200 = ((spx_p - spx_ma200) / spx_ma200 * 100.0) if (spx_p and spx_ma200) else None
    spx_200_txt = f"（S&P 500 距 200MA {spx_gap_200:+.1f}%）" if spx_gap_200 is not None else ""
    us_line = (
        f"{us_status}{spx_200_txt}：費半 {sox_chg:+.2f}%、那指 {ixic_chg:+.2f}%、標普 {spx_chg:+.2f}%；"
        f"{'長線年線多頭完整，以週線趨勢為主、不隨單日紅黑頻繁進出。' if spx_above_200 else 'S&P 500 落於 200MA 下方，留意科技權值波動與防禦節奏。'}"
    )

    ann_lvl = int(round(tw_ma240)) if tw_ma240 else int(lv.get("annualMa") or 39700)
    month_lvl = int(round(tw_ma20)) if tw_ma20 else int(lv.get("monthMa") or 40700)
    res_lvl = int(lv.get("resistance") or max(month_lvl, int(round(tw_ma60)) if tw_ma60 else month_lvl))
    sup_lvl = int(lv.get("support") or round(ann_lvl * 0.94))

    scenarios = [
        {
            "tone": "buy",
            "tag": "多頭續航劇本",
            "trigger": f"週線收盤穩居年線 ({ann_lvl:,}) 與季線之上",
            "action": "維持 90%–100% 核心底倉滿倉與核心 ETF 定期定額不中斷；紅盤順勢把弱勢個股與 2 倍槓桿換成市值核心。",
        },
        {
            "tone": "wait",
            "tag": "年線拉鋸劇本",
            "trigger": f"在 {sup_lvl:,}～{res_lvl:,}（年線 {ann_lvl:,} 附近）震盪洗盤",
            "action": "拒絕因單日紅黑被雙巴！核心 ETF 照常定期定額，只以每週最後交易日／美股週五收盤確認趨勢，嚴禁追高與融資。",
        },
        {
            "tone": "strong-sell",
            "tag": "空頭防禦劇本",
            "trigger": f"週線收盤有效跌破年線 ({ann_lvl:,}) 且失守 {sup_lvl:,}",
            "action": "將總持股水位降至 50%–65% 核心底倉、槓桿清零，保留現金等待重新站回年線或 RSI 落入 30 以下恐慌區再加碼。",
        },
    ]

    chips_badge = chips_status
    chips_tone_ui = "core" if chips_score >= 1 else ("trim" if chips_score <= -2 else "watch")
    stale_prefix = f"【註：籌碼基準日 {chips_date}，早於指數日 {index_date}】" if chips_stale else ""
    chips_summary = (
        f"{stale_prefix}外資現貨 {f_spot:+.1f} 億（佔量 {f_spot_pct:+.1f}%）、台指期未平倉淨額 {f_fut:+,d} 口；"
        f"投信 {t_spot:+.1f} 億、自營 {d_spot:+.1f} 億；上市融資 {m_chg:+.1f} 億。"
        + (
            "外資期貨空單偏高屬短線干擾，不因單日籌碼砍掉核心指數，但反彈優先調節弱勢股。"
            if f_fut <= -40000
            else "外資空單壓力相對可控，配合週線趨勢順勢抱牢權值核心。"
        )
    )

    if tnx_shock_bps is not None:
        if tnx_shock_bps >= 80:
            macro_badge = f"利率急飆 +{tnx_shock_bps} bps"
            macro_tone_ui = "warning"
        elif tnx_shock_bps >= 40:
            macro_badge = f"利率升溫 +{tnx_shock_bps} bps"
            macro_tone_ui = "watch"
        elif tnx_shock_bps <= -40:
            macro_badge = f"利率回落 {tnx_shock_bps} bps"
            macro_tone_ui = "core"
        else:
            macro_badge = "利率鈍化・相對中性"
            macro_tone_ui = "watch"
        shock_desc = f"（半年線 120MA={tnx_ma120:.2f}%，偏離 {tnx_shock_bps:+d} bps）"
    else:
        macro_badge = "利率中性觀察"
        macro_tone_ui = "watch"
        shock_desc = ""

    macro_summary = (
        f"美債 10Y 殖利率 {tnx_p:.2f}%{shock_desc}、USD/TWD {usd_twd:.2f}、USD/JPY {usd_jpy:.1f}。"
        + (
            "利率相對半年線急升逾 40 bps，實質壓抑成長股與長債估值，須提高防禦警覺。"
            if (tnx_shock_bps is not None and tnx_shock_bps >= 40)
            else "市場已逐步適應目前利率區間（相對半年線未見失控急飆），高利率常態下配置重現金流與核心龍頭、避開高槓桿與營建。"
        )
    )

    return {
        "market": {
            "modelVersion": "v3.2-core-floor",
            "badge": mkt_badge,
            "tone": mkt_tone,
            "stance": mkt_stance,
            "twLine": tw_line,
            "usLine": us_line,
            "rawScore": raw_sum,
            "effectiveScore": effective_score,
            "chipsWeightNote": chips_weight_note,
            "twAboveMa240": tw_above_240,
            "weeklyConfirmDay": is_weekly_confirm,
            "disciplineNote": (
                f"V3.2 核心底倉紀律（有效分 {effective_score:+d}｜{chips_weight_note}）："
                "建議水位＝股票佔「股票＋現金可投資池」比例；僅於每週台美收盤確認後正式調整底倉，週中波動僅供觀察不雙巴。"
            ),
            "twSignal": {
                "signalKey": tw_sig_key,
                "signalScore": tw_meta["score"],
                "signalLabel": tw_meta["label"],
                "signalTone": tw_meta["tone"],
                "suggestedEquityPct": eq_pct,
                "conviction": min(5, max(2, abs(tw_meta["score"]) + 2)),
            },
            "confirmedTwSignal": {
                "signalKey": confirmed_tw_key,
                "signalScore": confirmed_tw_meta["score"],
                "signalLabel": confirmed_tw_meta["label"],
                "signalTone": confirmed_tw_meta["tone"],
            },
            "usSignal": {
                "signalKey": us_sig_key,
                "signalScore": us_meta["score"],
                "signalLabel": us_meta["label"],
                "signalTone": us_meta["tone"],
                "suggestedEquityPct": us_eq_pct,
            },
            "confirmedUsSignal": {
                "signalKey": confirmed_us_key,
                "signalScore": confirmed_us_meta["score"],
                "signalLabel": confirmed_us_meta["label"],
                "signalTone": confirmed_us_meta["tone"],
            },
            "dimensions": [
                {"name": "台股趨勢(年/季線)", "score": tech_score, "status": tech_status, "tone": tech_tone},
                {"name": "台股籌碼(0.5x輔助)", "score": chips_score, "status": chips_status, "tone": chips_tone},
                {"name": "美股趨勢(200MA)", "score": us_score, "status": us_status, "tone": us_tone},
                {"name": "利率衝擊(vs半年線)", "score": macro_score, "status": macro_status, "tone": macro_tone},
            ],
            "scenarios": scenarios,
        },
        "chips": {
            "badge": chips_badge,
            "tone": chips_tone_ui,
            "summary": chips_summary,
        },
        "macro": {
            "badge": macro_badge,
            "tone": macro_tone_ui,
            "summary": macro_summary,
            "tnxMa120": round_num(tnx_ma120, 2) if tnx_ma120 else None,
            "tnxShockBps": tnx_shock_bps,
        },
    }


def _in_cooldown(
    key: str, cooldowns: dict[str, str], today: dt.date, cooldown_days: int
) -> bool:
    last_iso = cooldowns.get(key)
    if not last_iso:
        return False
    try:
        last_d = dt.date.fromisoformat(last_iso[:10])
    except ValueError:
        return False
    return (today - last_d).days < cooldown_days


def detect_alerts(
    data: dict[str, Any],
    prev_state: dict[str, Any],
    catalyst_news: list[dict[str, str]],
    now_tw: dt.datetime,
    data_health: dict[str, Any] | None = None,
    is_weekly_confirm: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """
    Generate:
      - ui_alerts: Current live alert board items saved in data/market_data.json
      - new_push_alerts: Candidate deduplicated push alerts (with dedupKey & cooldownDays;
                         persisted to sentKeys/alertCooldowns ONLY by send_alerts.py after delivery!)
      - next_state: Updated alert_state.json (freezing signal state when circuit breaker active)
    """
    today = now_tw.date()
    today_iso = today.isoformat()
    time_label = now_tw.strftime("%m/%d %H:%M")

    prev_mkt_sig = prev_state.get("lastConfirmedMarketSignal") or prev_state.get("lastMarketSignal")
    prev_us_sig = prev_state.get("lastConfirmedUsMarketSignal") or prev_state.get("lastUsMarketSignal")
    prev_stock_sigs: dict[str, str] = dict(prev_state.get("lastStockSignals") or {})
    prev_stock_prices: dict[str, float] = {
        k: float(v) for k, v in (prev_state.get("lastStockPrices") or {}).items() if v is not None
    }
    prev_twii_price = prev_state.get("lastTwiiPrice")
    prev_futures = prev_state.get("lastForeignFuturesNet")
    prev_futures_date = prev_state.get("lastForeignFuturesDate")
    sent_keys: list[str] = list(prev_state.get("sentKeys") or [])
    sent_set = set(sent_keys)
    cooldowns: dict[str, str] = dict(prev_state.get("alertCooldowns") or {})
    is_bootstrap = not bool(prev_stock_sigs)

    health = data_health or data.get("dataHealth") or {}
    signals_frozen = bool(health.get("signalsFrozen"))
    anomaly_syms = {x.get("symbol") for x in (health.get("anomalyStocks") or []) if x.get("symbol")}

    ui_alerts: list[dict[str, Any]] = []
    new_push: list[dict[str, Any]] = []
    batch_push_keys: set[str] = set()

    def emit(
        alert_id: str,
        severity: str,
        category: str,
        cat_label: str,
        title: str,
        detail: str,
        symbol: str | None = None,
        link: str | None = None,
        push_worthy: bool = True,
        dedup_key: str | None = None,
        cooldown_days: int = 0,
    ) -> None:
        # True circuit breaker: suppress signal_flip, price_trigger, macro_alert from BOTH UI & push
        if signals_frozen and category in ("signal_flip", "price_trigger", "macro_alert"):
            return

        d_key = dedup_key or alert_id
        item: dict[str, Any] = {
            "id": alert_id,
            "dedupKey": d_key,
            "cooldownDays": cooldown_days,
            "severity": severity,
            "category": category,
            "categoryLabel": cat_label,
            "title": title,
            "detail": detail,
            "time": time_label,
        }
        if symbol:
            item["symbol"] = symbol
        if link:
            item["link"] = link
        ui_alerts.append(item)

        if not push_worthy or d_key in batch_push_keys:
            return
        if cooldown_days > 0:
            if _in_cooldown(d_key, cooldowns, today, cooldown_days):
                return
        else:
            if d_key in sent_set:
                return

        new_push.append(item)
        batch_push_keys.add(d_key)

    # 0. Data Health Circuit-Breaker / Degraded Alert (holiday-aware)
    if signals_frozen:
        issue_txt = "；".join(health.get("issues") or ["核心行情資料過期或異常"])
        emit(
            f"{today_iso}:data_circuit_breaker",
            "critical",
            "data_health",
            "資料異常熔斷",
            "🚨 資料源過期或失敗，已自動凍結買賣推播與評級",
            f"偵測異常：{issue_txt}。（已排除台灣與美國休市日，並保留上一版健康狀態）",
            push_worthy=True,
            dedup_key="data_circuit_breaker",
            cooldown_days=1,
        )
    elif health.get("status") == "degraded" and health.get("issues"):
        emit(
            f"{today_iso}:data_degraded",
            "info",
            "data_health",
            "資料部分延遲",
            "部分行情來源延遲或異常（已啟動保護機制）",
            "；".join(health.get("issues") or []),
            push_worthy=False,
        )

    signals = data.get("dailySignals") or {}
    mkt_obj = signals.get("market") or {}
    mkt_sig_obj = mkt_obj.get("twSignal") or {}
    us_sig_obj = mkt_obj.get("usSignal") or {}
    curr_mkt_sig = mkt_sig_obj.get("signalKey") or "hold_wait"
    curr_us_sig = us_sig_obj.get("signalKey") or "hold_wait"

    next_confirmed_mkt_sig = prev_mkt_sig or curr_mkt_sig
    next_confirmed_us_sig = prev_us_sig or curr_us_sig
    next_tw_above_240 = prev_state.get("lastTwAboveMa240")
    if next_tw_above_240 is None:
        next_tw_above_240 = mkt_obj.get("twAboveMa240")

    idx_map = {i.get("symbol"): i for i in data.get("indices", [])}
    twii = idx_map.get("^TWII") or {}
    tw_p = float(twii.get("price") or 0)

    next_stock_sigs: dict[str, str] = dict(prev_stock_sigs)
    next_stock_prices: dict[str, float] = dict(prev_stock_prices)
    chips = (data.get("taiwan") or {}).get("chips") or {}
    f_spot = float(chips.get("foreignSpotBillion") or 0)
    f_fut = int(chips.get("foreignFuturesNet") or 0)
    fut_date = (data.get("taiwan") or {}).get("futuresDate") or (data.get("taiwan") or {}).get("chipsDate")

    if not signals_frozen:
        # 1A. Taiwan Market rating transition (Strict Weekly Confirmation; mid-week extreme is advisory only)
        if prev_mkt_sig and prev_mkt_sig != curr_mkt_sig:
            old_lbl = SIGNAL_META.get(prev_mkt_sig, {}).get("label", prev_mkt_sig)
            new_lbl = SIGNAL_META.get(curr_mkt_sig, {}).get("label", curr_mkt_sig)
            is_extreme = curr_mkt_sig in ("strong_buy", "strong_sell")
            if is_weekly_confirm:
                sev = "critical" if is_extreme else "high"
                emit(
                    f"{today_iso}:mkt_flip:{prev_mkt_sig}->{curr_mkt_sig}",
                    sev,
                    "signal_flip",
                    "台股大盤評級轉換（週線確認）",
                    f"台股大盤建議轉換：{old_lbl} → {new_lbl}（建議水位 {mkt_sig_obj.get('suggestedEquityPct', '--')}）",
                    mkt_obj.get("stance", ""),
                    push_worthy=True,
                )
                next_confirmed_mkt_sig = curr_mkt_sig
            elif is_extreme:
                # Mid-week extreme: warn user with 3-day cooldown, but DO NOT overwrite confirmed regime!
                emit(
                    f"{today_iso}:mkt_midweek_extreme:{curr_mkt_sig}",
                    "high",
                    "signal_flip",
                    "週中極端預警（待週線確認）",
                    f"台股盤勢出現極端訊號：{old_lbl} → {new_lbl}（尚未週線確認）",
                    f"此為週中預警，依 V3.2 抗雙巴紀律須待週五／美股週五收盤確認才正式調倉。{mkt_obj.get('stance', '')}",
                    push_worthy=True,
                    dedup_key=f"mkt_midweek_extreme:{curr_mkt_sig}",
                    cooldown_days=3,
                )
            else:
                emit(
                    f"{today_iso}:mkt_midweek:{prev_mkt_sig}->{curr_mkt_sig}",
                    "info",
                    "signal_flip",
                    "週中觀察（待週線確認）",
                    f"台股評級週中變動：{old_lbl} → {new_lbl}（本週確認仍為「{old_lbl}」）",
                    f"依 V3.2 抗雙巴紀律，待週線收盤維持「{new_lbl}」才觸發正式調倉推播。",
                    push_worthy=False,
                )
        if is_weekly_confirm:
            next_confirmed_mkt_sig = curr_mkt_sig
            next_tw_above_240 = mkt_obj.get("twAboveMa240")

        # 1B. US Market rating transition (previously unmonitored!)
        if prev_us_sig and prev_us_sig != curr_us_sig:
            old_u = SIGNAL_META.get(prev_us_sig, {}).get("label", prev_us_sig)
            new_u = SIGNAL_META.get(curr_us_sig, {}).get("label", curr_us_sig)
            is_u_extreme = curr_us_sig in ("strong_buy", "strong_sell")
            if is_weekly_confirm:
                emit(
                    f"{today_iso}:us_mkt_flip:{prev_us_sig}->{curr_us_sig}",
                    "critical" if is_u_extreme else "high",
                    "signal_flip",
                    "美股大盤評級轉換（週線確認）",
                    f"美股大盤建議轉換：{old_u} → {new_u}（建議水位 {us_sig_obj.get('suggestedEquityPct', '--')}）",
                    mkt_obj.get("usLine", ""),
                    push_worthy=True,
                )
                next_confirmed_us_sig = curr_us_sig
            elif is_u_extreme:
                emit(
                    f"{today_iso}:us_midweek_extreme:{curr_us_sig}",
                    "high",
                    "signal_flip",
                    "美股週中極端預警（待週線確認）",
                    f"美股盤勢觸及極端訊號：{old_u} → {new_u}（尚未週線確認）",
                    mkt_obj.get("usLine", ""),
                    push_worthy=True,
                    dedup_key=f"us_midweek_extreme:{curr_us_sig}",
                    cooldown_days=3,
                )
            else:
                emit(
                    f"{today_iso}:us_midweek:{prev_us_sig}->{curr_us_sig}",
                    "info",
                    "signal_flip",
                    "美股週中觀察（待週線確認）",
                    f"美股評級週中變動：{old_u} → {new_u}（確認狀態仍為「{old_u}」）",
                    mkt_obj.get("usLine", ""),
                    push_worthy=False,
                )
        if is_weekly_confirm:
            next_confirmed_us_sig = curr_us_sig

        # 2. TWII key level breakout/breakdown (Edge-Triggered + 7-day cooldown -> stops daily spam!)
        lv = (data.get("taiwan") or {}).get("keyLevels") or {}
        res_lvl = float(lv.get("resistance") or 40000)
        sup_lvl = float(lv.get("support") or 36800)
        crossed_above_res = prev_twii_price is not None and float(prev_twii_price) < res_lvl <= tw_p
        crossed_below_sup = prev_twii_price is not None and float(prev_twii_price) > sup_lvl >= tw_p
        if tw_p >= res_lvl:
            emit(
                f"{today_iso}:twii_above:{int(res_lvl)}",
                "critical" if crossed_above_res else "high",
                "price_trigger",
                "大盤突破訊號",
                f"加權指數站上 {res_lvl:,.0f} 關鍵壓力（現 {tw_p:,.0f}）",
                "外資台指期高檔空單面臨軋空回補壓力，留意順勢於紅盤處理弱勢股。",
                push_worthy=(crossed_above_res or not is_bootstrap),
                dedup_key=f"twii_above:{int(res_lvl)}",
                cooldown_days=0 if crossed_above_res else 7,
            )
        elif tw_p and tw_p <= sup_lvl:
            emit(
                f"{today_iso}:twii_below:{int(sup_lvl)}",
                "critical",
                "price_trigger",
                "大盤破位警示",
                f"加權指數跌破 {sup_lvl:,.0f} 支撐（現 {tw_p:,.0f}）",
                "啟動防禦劇本：暫停個股加碼、嚴禁槓桿，等待籌碼清洗落底。",
                push_worthy=(crossed_below_sup or not is_bootstrap),
                dedup_key=f"twii_below:{int(sup_lvl)}",
                cooldown_days=0 if crossed_below_sup else 7,
            )

        # 3. Stock rating transitions, extreme states (cooldown), edge-triggered price triggers, sharp moves
        for stk in data.get("stocks", []):
            sym = stk["symbol"]
            code = stk.get("displayCode") or sym
            name = stk.get("name") or sym
            price = float(stk.get("price") or 0)
            chg_pct = float(stk.get("changePct") or 0)
            rsi = stk.get("rsi14")
            strat = stk.get("strategy") or {}
            curr_sig = strat.get("signalKey") or "hold_wait"
            curr_lbl = strat.get("signalLabel") or SIGNAL_META.get(curr_sig, {}).get("label", curr_sig)

            prev_sig = prev_stock_sigs.get(sym)
            prev_p = prev_stock_prices.get(sym)
            next_stock_sigs[sym] = curr_sig
            if price > 0:
                next_stock_prices[sym] = price

            stk_date = str(stk.get("lastDate") or today_iso)
            if sym in anomaly_syms:
                emit(
                    f"{stk_date}:anomaly:{sym}",
                    "high",
                    "data_health",
                    "疑似分割／報價異常",
                    f"{code} {name} 單日變動 {chg_pct:+.1f}%（已暫停價位警報）",
                    "單日變動逾 40%，疑似除權息、拆併股或資料源異常；請人工確認後再調整觸發價。",
                    symbol=sym,
                    push_worthy=True,
                    dedup_key=f"anomaly:{sym}:{stk_date}",
                )
                continue

            is_lev = "槓桿" in str(stk.get("market", ""))
            move_thresh = 12.0 if is_lev else 6.0
            sharp_now = abs(chg_pct) >= move_thresh
            emitted_extreme = False

            if prev_sig and prev_sig != curr_sig:
                old_lbl = SIGNAL_META.get(prev_sig, {}).get("label", prev_sig)
                old_dir = SIGNAL_META.get(prev_sig, {}).get("dir")
                new_dir = SIGNAL_META.get(curr_sig, {}).get("dir")
                is_dir_flip = (old_dir != new_dir) or curr_sig in ("strong_buy", "strong_sell")
                emit(
                    f"{today_iso}:sig_flip:{sym}:{prev_sig}->{curr_sig}",
                    "critical" if is_dir_flip else "high",
                    "signal_flip",
                    "個股評級轉換",
                    f"{code} {name} 建議轉換：{old_lbl} → {curr_lbl}",
                    f"最新報價 {price}（日 {chg_pct:+.2f}%）。{strat.get('nextStep', '')}",
                    symbol=sym,
                    push_worthy=True,
                    dedup_key=f"sig_flip:{sym}:{prev_sig}->{curr_sig}",
                    cooldown_days=3,
                )
                emitted_extreme = True
            elif curr_sig in ("strong_buy", "strong_sell"):
                # Prevent daily spam on steady strong_sell holdings (MUU/LITX):
                # Push once per trading-session date on sharp move window, otherwise 7-day cooldown.
                emit(
                    f"{stk_date}:extreme_sig:{sym}:{curr_sig}",
                    "critical" if sharp_now else "high",
                    "signal_flip",
                    "強烈訊號＋急漲窗口"
                    if (curr_sig == "strong_sell" and chg_pct >= move_thresh)
                    else ("強烈訊號警戒" if curr_sig == "strong_sell" else "強烈買進訊號"),
                    f"{code} {name} 處於「{curr_lbl}」（{price}｜日 {chg_pct:+.2f}%）",
                    strat.get("nextStep") or strat.get("shortReason") or "",
                    symbol=sym,
                    push_worthy=(sharp_now or not is_bootstrap),
                    dedup_key=(f"sharp_extreme:{sym}:{stk_date}" if sharp_now else f"extreme_sig:{sym}:{curr_sig}"),
                    cooldown_days=0 if sharp_now else 7,
                )
                emitted_extreme = True

            # Edge-triggered + 7-day cooldown price trigger checks
            triggers = strat.get("alertTriggers") or {}
            above = triggers.get("above")
            below = triggers.get("below")
            if above is not None and price >= float(above):
                crossed_up = prev_p is not None and prev_p < float(above) <= price
                emit(
                    f"{today_iso}:price_above:{sym}:{above}",
                    "critical" if crossed_up else "high",
                    "price_trigger",
                    "關鍵價位觸發",
                    f"{code} {name} 觸及上檔觸發價 {above}（現 {price}）",
                    triggers.get("aboveMsg") or strat.get("nextStep", ""),
                    symbol=sym,
                    push_worthy=(crossed_up or not is_bootstrap),
                    dedup_key=f"price_above:{sym}:{above}",
                    cooldown_days=0 if crossed_up else 7,
                )
            elif below is not None and price > 0 and price <= float(below):
                crossed_dn = prev_p is not None and prev_p > float(below) >= price
                emit(
                    f"{today_iso}:price_below:{sym}:{below}",
                    "critical" if crossed_dn else "high",
                    "price_trigger",
                    "關鍵價位觸發",
                    f"{code} {name} 觸及下檔觸發價 {below}（現 {price}）",
                    triggers.get("belowMsg") or strat.get("nextStep", ""),
                    symbol=sym,
                    push_worthy=(crossed_dn or not is_bootstrap),
                    dedup_key=f"price_below:{sym}:{below}",
                    cooldown_days=0 if crossed_dn else 7,
                )

            # Sharp single-day move (deduped per stock's own trading date so US Friday doesn't re-alert Mon TPE)
            if (not emitted_extreme) and sharp_now:
                direction = "急漲" if chg_pct > 0 else "重挫"
                move_dir = "up" if chg_pct > 0 else "down"
                emit(
                    f"{stk_date}:sharp_move:{sym}:{move_dir}",
                    "critical" if abs(chg_pct) >= move_thresh * 1.3 else "high",
                    "price_trigger",
                    "單日劇烈波動",
                    f"{code} {name} 單日{direction} {chg_pct:+.2f}%（現 {price}）",
                    f"目前建議：{curr_lbl}。{strat.get('nextStep', '')}",
                    symbol=sym,
                    push_worthy=(not is_bootstrap) or abs(chg_pct) >= 12.0,
                    dedup_key=f"sharp_move:{sym}:{stk_date}:{move_dir}",
                )

            # Extreme RSI oversold / overbought (5-day cooldown to avoid daily nagging)
            if rsi is not None and (float(rsi) <= 28.0 or float(rsi) >= 75.0):
                rsi_side = "low" if float(rsi) <= 28.0 else "high"
                rsi_lbl = "極度超賣" if rsi_side == "low" else "過熱超買"
                emit(
                    f"{today_iso}:rsi:{sym}:{rsi_side}",
                    "high",
                    "price_trigger",
                    f"技術指標{rsi_lbl}",
                    f"{code} {name} RSI(14)={float(rsi):.1f}（{rsi_lbl}）",
                    f"目前建議：{curr_lbl}。{strat.get('flipRule', '')}",
                    symbol=sym,
                    push_worthy=(not is_bootstrap),
                    dedup_key=f"rsi:{sym}:{rsi_side}",
                    cooldown_days=5,
                )

        # 4. Macro & Chips alerts (consistent with V3.2 relative rate-shock — NO hardcoded 5.0%!)
        tnx = idx_map.get("^TNX") or {}
        tnx_p = float(tnx.get("price") or 0)
        tnx_chg_bp = round(float(tnx.get("change") or 0) * 100)
        tnx_date = str(tnx.get("lastDate") or today_iso)
        tnx_shock_bps = (signals.get("macro") or {}).get("tnxShockBps")
        is_rate_jump = abs(tnx_chg_bp) >= 12
        is_rate_shock = tnx_shock_bps is not None and tnx_shock_bps >= 80
        if is_rate_jump or is_rate_shock:
            shock_lbl = f"｜距半年線 {tnx_shock_bps:+d} bps" if tnx_shock_bps is not None else ""
            emit(
                f"{tnx_date}:macro_tnx:{'jump' if is_rate_jump else 'shock'}",
                "high",
                "macro_alert",
                "總經利率警示",
                f"美債 10Y 殖利率異動：{tnx_p:.2f}%（日 {tnx_chg_bp:+d} bps{shock_lbl}）",
                "殖利率相對半年線急升或單日劇烈跳升，實質壓抑成長股估值、長債報價與壽險／營建族群。",
                push_worthy=True,
                dedup_key=(f"macro_tnx_jump:{tnx_date}" if is_rate_jump else "macro_tnx_shock"),
                cooldown_days=0 if is_rate_jump else 5,
            )

        if not bool(health.get("chipsStaleVsIndex")):
            tw_vol = float((data.get("taiwan") or {}).get("volumeBillion") or 0)
            f_spot_pct = (abs(f_spot) / tw_vol * 100.0) if tw_vol > 0 else 0.0
            if abs(f_spot) >= 300.0 or (abs(f_spot) >= 200.0 and f_spot_pct >= 4.0):
                act = "大舉買超" if f_spot > 0 else "大舉賣超"
                chips_d = (data.get("taiwan") or {}).get("chipsDate") or today_iso
                emit(
                    f"{chips_d}:chips_foreign_spot:{'buy' if f_spot > 0 else 'sell'}",
                    "high",
                    "macro_alert",
                    "外資籌碼異動",
                    f"外資現貨單日{act} {f_spot:+.1f} 億（期貨淨額 {f_fut:+,d} 口）",
                    (signals.get("chips") or {}).get("summary", ""),
                )

        # Only compute futures delta when TAIFEX report date actually advanced!
        fut_date_advanced = bool(
            fut_date and (not prev_futures_date or str(fut_date) > str(prev_futures_date))
        )
        if prev_futures is not None and fut_date_advanced and abs(f_fut - int(prev_futures)) >= 10000:
            delta_f = f_fut - int(prev_futures)
            emit(
                f"{fut_date}:chips_fut_jump:{delta_f // 1000}",
                "high",
                "macro_alert",
                "外資期貨急變",
                f"外資台指期單日淨部位變動 {delta_f:+,d} 口（現 {f_fut:+,d} 口）",
                "外資期貨部位出現萬口級大幅調整，留意台股短線轉折訊號。",
            )

    # 5. Upcoming High-Impact Event Reminders (D-0, D-1, and D-2..D-4 for UI radar)
    for ev in data.get("events") or []:
        ev_date = ev.get("date")
        if not ev_date:
            continue
        try:
            d_ev = dt.date.fromisoformat(ev_date)
            diff = (d_ev - today).days
        except Exception:
            continue
        if diff in (0, 1) and ev.get("impact") == "high":
            when = "今天登場" if diff == 0 else "明天登場"
            emit(
                f"{today_iso}:event_d{diff}:{ev_date}:{ev.get('title','')[:18]}",
                "high",
                "event_reminder",
                f"大事提醒・{when}",
                f"【{ev.get('marketLabel','')}】{ev.get('title','')}",
                f"{ev.get('timeTaipei','')}｜{ev.get('summary','')}",
            )
        elif 2 <= diff <= 4 and ev.get("impact") == "high":
            emit(
                f"{today_iso}:event_soon:{ev_date}",
                "info",
                "event_reminder",
                f"本週大事・D-{diff}",
                f"【{ev.get('marketLabel','')}】{ev.get('title','')}",
                f"{ev.get('dateLabel','')} {ev.get('timeTaipei','')}｜{ev.get('summary','')}",
                push_worthy=False,
            )

    # 6. Stock & Macro Breaking News Catalyst Detector (Strict: Topic/Stock AND Pure Event Catalyst)
    news_hits = 0
    for n in catalyst_news:
        title = n.get("title") or ""
        title_low = title.lower()
        matched_kw = [kw for kw in HIGH_IMPACT_NEWS_KEYWORDS if kw.lower() in title_low]
        if not matched_kw:
            continue
        matched_sym = None
        for stk in data.get("stocks", []):
            kws = (stk.get("strategy") or {}).get("newsKeywords") or [stk.get("name", ""), stk.get("displayCode", "")]
            if any(k and k.lower() in title_low for k in kws):
                matched_sym = stk["symbol"]
                break
        matched_macro = any(mt.lower() in title_low for mt in MACRO_NEWS_TOPICS)
        # Must match either a tracked stock OR a macro topic alongside a real catalyst keyword
        if not matched_sym and not matched_macro:
            continue
        h_key = hashlib.sha1(title.encode("utf-8")).hexdigest()[:10]
        cat_lbl = "個股重大消息" if matched_sym else "總經重大消息"
        emit(
            f"news:{h_key}",
            "high",
            "breaking_news",
            cat_lbl,
            title,
            f"{n.get('source','')} ・ {n.get('published','')}（催化詞：{'、'.join(matched_kw[:3])}）",
            symbol=matched_sym,
            link=n.get("link") or None,
            push_worthy=(not is_bootstrap),
            dedup_key=f"news:{h_key}",
        )
        news_hits += 1
        if news_hits >= 4:
            break

    sev_rank = {"critical": 0, "high": 1, "info": 2}
    ui_alerts.sort(key=lambda a: sev_rank.get(a["severity"], 9))
    new_push.sort(key=lambda a: sev_rank.get(a["severity"], 9))

    # Prune expired cooldown entries (> 30 days)
    pruned_cooldowns: dict[str, str] = {}
    for k, d_iso in cooldowns.items():
        try:
            if (today - dt.date.fromisoformat(d_iso[:10])).days <= 30:
                pruned_cooldowns[k] = d_iso
        except ValueError:
            continue

    # Note: Do NOT pre-mark `new_push` in sentKeys / alertCooldowns here!
    # send_alerts.py atomically marks delivered keys ONLY after a channel succeeds.
    next_state: dict[str, Any] = {
        "schemaVersion": 3,
        "lastRunAt": now_tw.isoformat(timespec="seconds"),
        "lastMarketSignal": prev_state.get("lastMarketSignal") if signals_frozen else curr_mkt_sig,
        "lastConfirmedMarketSignal": next_confirmed_mkt_sig,
        "lastUsMarketSignal": prev_state.get("lastUsMarketSignal") if signals_frozen else curr_us_sig,
        "lastConfirmedUsMarketSignal": next_confirmed_us_sig,
        "lastTwAboveMa240": next_tw_above_240,
        "lastTwiiPrice": prev_twii_price if signals_frozen else (tw_p or prev_twii_price),
        "lastForeignFuturesNet": prev_futures if signals_frozen else f_fut,
        "lastForeignFuturesDate": prev_futures_date if signals_frozen else (fut_date or prev_futures_date),
        "lastStockSignals": next_stock_sigs,
        "lastStockPrices": next_stock_prices,
        "sentKeys": sent_keys[-200:],
        "alertCooldowns": pruned_cooldowns,
    }
    if prev_state.get("twHolidaysCache"):
        next_state["twHolidaysCache"] = prev_state["twHolidaysCache"]
    return ui_alerts[:12], new_push[:10], next_state


def main() -> None:
    if not DATA_PATH.exists():
        raise FileNotFoundError(f"Seed file missing: {DATA_PATH}")

    data = json.loads(DATA_PATH.read_text(encoding="utf-8"))
    prev_state = (
        json.loads(STATE_PATH.read_text(encoding="utf-8"))
        if STATE_PATH.exists()
        else {}
    )
    prev_daily_signals = data.get("dailySignals")
    now_tw = dt.datetime.now(TZ_TAIPEI)

    # Load Taiwan & US market holiday calendars (with persistent cache in alert_state.json)
    yr = now_tw.year
    tw_holidays_cache: dict[str, list[str]] = dict(prev_state.get("twHolidaysCache") or {})
    tw_years = [yr]
    if now_tw.month == 1:
        tw_years.append(yr - 1)
    elif now_tw.month == 12:
        tw_years.append(yr + 1)
    tw_holidays: set[dt.date] = set()
    for y_item in tw_years:
        tw_holidays |= fetch_twse_holidays(y_item, cache=tw_holidays_cache)
    # Keep cache compact (current year +/- 1)
    tw_holidays_cache = {
        k: v for k, v in tw_holidays_cache.items() if k.isdigit() and abs(int(k) - yr) <= 1
    }
    prev_state["twHolidaysCache"] = tw_holidays_cache

    us_holidays: set[dt.date] = (
        us_market_holidays(yr - 1) | us_market_holidays(yr) | us_market_holidays(yr + 1)
    )
    tw_weekly_confirm = is_tw_weekly_confirm_day(now_tw, tw_holidays)
    us_weekly_confirm = is_us_weekly_confirm_window(now_tw, us_holidays)
    weekly_confirm = tw_weekly_confirm or us_weekly_confirm

    yahoo_ok = 0
    yahoo_total = 0

    # 1. FX Rates
    for sym, key, chg_key, pct_key in (
        ("TWD=X", "USD_TWD", "USD_TWD_chg", "USD_TWD_pct"),
        ("HKDTWD=X", "HKD_TWD", None, "HKD_TWD_pct"),
        ("JPY=X", "USD_JPY", None, None),
    ):
        yahoo_total += 1
        res = fetch_yahoo_chart(sym, "1mo")
        if res and res["price"]:
            yahoo_ok += 1
            data["fx"][key] = res["price"]
            if chg_key and res["change"] is not None:
                data["fx"][chg_key] = res["change"]
            if pct_key and res["changePct"] is not None:
                data["fx"][pct_key] = res["changePct"]
        time.sleep(0.2)

    # 2. Indices (2y for ^TWII to guarantee >=240 trading days; 1y for US/TNX for MA120/MA200)
    for idx_obj in data.get("indices", []):
        sym = idx_obj["symbol"]
        yahoo_total += 1
        rng = "2y" if sym == "^TWII" else "1y"
        res = fetch_yahoo_chart(sym, rng)
        if res and res["price"] is not None:
            yahoo_ok += 1
            for field in (
                "price", "change", "changePct", "weekPct",
                "ma5", "ma20", "ma60", "ma120", "ma200", "ma240", "rsi14",
                "high52w", "low52w", "sparkline", "lastDate",
            ):
                if res.get(field) is not None:
                    idx_obj[field] = res[field]
            if sym == "^TWII":
                if res.get("ma240"):
                    data["taiwan"]["keyLevels"]["annualMa"] = round(res["ma240"])
                if res.get("ma20"):
                    data["taiwan"]["keyLevels"]["monthMa"] = round(res["ma20"])
                if res.get("lastDate"):
                    data["taiwan"]["indexDate"] = res["lastDate"]
                    data["taiwan"]["date"] = res["lastDate"]
                # Keep resistance dynamic if market decisively broke far above stale static resistance
                cur_res = float(data["taiwan"]["keyLevels"].get("resistance") or 40000)
                if res["price"] > cur_res * 1.02 and res.get("ma60") and res["ma60"] > res["price"]:
                    data["taiwan"]["keyLevels"]["resistance"] = round(res["ma60"])
                elif res["price"] > cur_res * 1.02 and res.get("ma200") and res["ma200"] > res["price"]:
                    data["taiwan"]["keyLevels"]["resistance"] = round(res["ma200"])
        time.sleep(0.25)

    # 3. Tracked Stocks
    for stk in data.get("stocks", []):
        sym = stk["symbol"]
        yahoo_total += 1
        res = fetch_yahoo_chart(sym, "6mo")
        if res and res["price"] is not None:
            yahoo_ok += 1
            for field in (
                "price", "prevClose", "change", "changePct", "momPct",
                "ma5", "ma20", "ma60", "rsi14", "high52w", "low52w", "sparkline", "lastDate",
            ):
                if res.get(field) is not None:
                    stk[field] = res[field]
        time.sleep(0.25)

    # 4. TWSE Institutional Chips & Margin (separate dates — NEVER overwrite taiwan.date backward!)
    twse_res = fetch_twse_chips()
    if twse_res:
        if "chipsDate" in twse_res:
            data["taiwan"]["chipsDate"] = twse_res["chipsDate"]
            if not data["taiwan"].get("date"):
                data["taiwan"]["date"] = twse_res["chipsDate"]
        if "volumeBillion" in twse_res:
            data["taiwan"]["volumeBillion"] = twse_res["volumeBillion"]
        if "volumeDate" in twse_res:
            data["taiwan"]["volumeDate"] = twse_res["volumeDate"]
        if "marginDate" in twse_res:
            data["taiwan"]["marginDate"] = twse_res["marginDate"]
        for k in (
            "foreignSpotBillion",
            "trustSpotBillion",
            "dealerSpotBillion",
            "totalInstBillion",
            "marginBalanceBillion",
            "marginChangeBillion",
        ):
            if k in twse_res:
                data["taiwan"]["chips"][k] = twse_res[k]

    # 5. TAIFEX Foreign TX Futures Net OI (with report date)
    tx_res = fetch_taifex_futures()
    if tx_res is not None:
        data["taiwan"]["chips"]["foreignFuturesNet"] = tx_res["net"]
        if tx_res.get("date"):
            data["taiwan"]["futuresDate"] = tx_res["date"]

    # 6. Google News RSS (Taipei TZ, 48h freshness) & auto-rolling calendar events
    news_items, catalyst_news = fetch_google_news(now_tw)
    if news_items:
        data["news"] = news_items
    ensure_rolling_events(data, now_tw)

    # 7. Holiday-aware Data Health & Circuit Breaker check
    data_health = evaluate_data_health(
        data=data,
        yahoo_ok=yahoo_ok,
        yahoo_total=yahoo_total,
        twse_ok=bool(twse_res),
        taifex_ok=(tx_res is not None),
        now_tw=now_tw,
        tw_holidays=tw_holidays,
        us_holidays=us_holidays,
    )
    data["dataHealth"] = data_health

    # 8. Evaluate signals (preserve previous healthy dailySignals if circuit breaker is active!)
    anomaly_syms = {x.get("symbol") for x in (data_health.get("anomalyStocks") or []) if x.get("symbol")}
    if not data_health.get("signalsFrozen"):
        evaluate_stock_signals(data, anomaly_symbols=anomaly_syms)
        data["dailySignals"] = build_daily_signals(
            data,
            prev_state=prev_state,
            is_weekly_confirm=weekly_confirm,
            data_health=data_health,
        )
    elif prev_daily_signals:
        frozen_copy = json.loads(json.dumps(prev_daily_signals))
        if isinstance(frozen_copy.get("market"), dict):
            frozen_copy["market"]["frozen"] = True
            frozen_copy["market"]["frozenReason"] = "；".join(data_health.get("issues") or [])
        data["dailySignals"] = frozen_copy

    # 9. Detect event-driven alerts (edge-triggered + cooldown; delivery persisted by send_alerts.py)
    ui_alerts, new_push_alerts, next_state = detect_alerts(
        data,
        prev_state,
        catalyst_news or data.get("news", []),
        now_tw,
        data_health=data_health,
        is_weekly_confirm=weekly_confirm,
    )
    data["alerts"] = ui_alerts

    any_live = (yahoo_ok > 0) or bool(twse_res) or (tx_res is not None) or bool(news_items)
    data["sourceStatus"] = {
        "yahoo": f"ok ({yahoo_ok}/{yahoo_total})" if yahoo_ok else "fallback",
        "twse": "ok" if twse_res else "fallback",
        "taifex": "ok" if tx_res is not None else "fallback",
        "news": f"ok ({len(news_items)})" if news_items else "fallback",
    }
    if any_live:
        data["updatedAt"] = now_tw.isoformat(timespec="seconds")
        data["updatedAtTaipei"] = now_tw.strftime("%Y/%m/%d %H:%M 台北時間")

    DATA_PATH.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    STATE_PATH.write_text(
        json.dumps(next_state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    PENDING_ALERTS_PATH.write_text(
        json.dumps(
            {
                "generatedAtTaipei": data.get("updatedAtTaipei"),
                "todayIso": now_tw.date().isoformat(),
                "statePath": str(STATE_PATH),
                "dataHealth": data_health,
                "marketSignal": (data.get("dailySignals") or {}).get("market", {}).get("twSignal", {}),
                "alerts": new_push_alerts,
                "boardPreview": ui_alerts[:5],
            },
            ensure_ascii=False,
            indent=2,
        ) + "\n",
        encoding="utf-8",
    )
    print(
        f"Done. Source status: {data['sourceStatus']} | "
        f"Health: {data_health['status']} (TW missed={data_health['tw']['missedTradingDays']}d, "
        f"US missed={data_health['us']['missedTradingDays']}d, "
        f"weeklyConfirm=TW:{tw_weekly_confirm}/US:{us_weekly_confirm}) | "
        f"UI alerts: {len(ui_alerts)} | Candidate push alerts: {len(new_push_alerts)}"
    )


if __name__ == "__main__":
    main()
