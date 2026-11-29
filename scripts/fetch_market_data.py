#!/usr/bin/env python3
"""
Automated daily market data fetcher for GitHub Actions.
Zero external dependencies (Python 3 standard library only).

Updates data/market_data.json with:
  1. Yahoo Finance v8 Chart API: Global & Taiwan indices, FX rates, and tracked stocks
     (close, daily %, 1M %, 5/20/60/240 MA, RSI-14, 52W high/low, 20-day sparkline).
  2. TWSE Open API: Institutional spot net buy/sell (BFI82U), daily turnover (FMTQIK),
     and margin balance (MI_MARGN).
  3. TAIFEX OpenAPI: Foreign TX futures net open interest.
  4. Google News RSS (zh-TW): Latest Taiwan / US / AI headlines.

Resilient merge: Loads existing data/market_data.json first and only overwrites
fields when upstream endpoints return valid data, ensuring holiday/weekend runs
never blank out the dashboard.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import pathlib
import re
import ssl
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parent.parent
DATA_PATH = ROOT / "data" / "market_data.json"

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

TZ_TAIPEI = dt.timezone(dt.timedelta(hours=8))


def http_get(url: str, timeout: int = 15, verify_ssl: bool = True) -> bytes:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept": "application/json, application/xml, text/xml, */*",
            "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
        },
    )
    ctx = None
    if not verify_ssl:
        ctx = ssl._create_unverified_context()
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        return resp.read()


def http_get_json(url: str, timeout: int = 15, verify_ssl: bool = True) -> Any:
    raw = http_get(url, timeout=timeout, verify_ssl=verify_ssl)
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


def fetch_yahoo_chart(symbol: str, range_str: str = "6mo") -> dict[str, Any] | None:
    encoded = urllib.parse.quote(symbol, safe="")
    for host in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
        url = f"https://{host}/v8/finance/chart/{encoded}?range={range_str}&interval=1d"
        try:
            payload = http_get_json(url, timeout=14)
            result = (payload.get("chart") or {}).get("result")
            if not result:
                continue
            item = result[0]
            meta = item.get("meta") or {}
            quote = ((item.get("indicators") or {}).get("quote") or [{}])[0]
            timestamps = item.get("timestamp") or []
            raw_closes = quote.get("close") or []
            raw_highs = quote.get("high") or []
            raw_lows = quote.get("low") or []

            closes: list[float] = []
            valid_ts: list[int] = []
            for idx, c in enumerate(raw_closes):
                if c is not None and not math.isnan(float(c)):
                    closes.append(float(c))
                    if idx < len(timestamps):
                        valid_ts.append(int(timestamps[idx]))

            if len(closes) < 2:
                continue

            price = float(meta.get("regularMarketPrice") or closes[-1])
            # Determine accurate previous close
            if abs(price - closes[-1]) < 1e-6:
                prev_close = closes[-2]
            else:
                prev_close = float(meta.get("chartPreviousClose") or closes[-1])
                if len(closes) >= 2 and abs(prev_close - closes[0]) < 1e-6:
                    prev_close = closes[-2]

            # Prefer explicit previousClose when available in meta
            if meta.get("regularMarketPrice") and len(closes) >= 2:
                # If last bar already reflects regularMarketPrice, prior bar is yesterday
                if abs(closes[-1] - price) / max(abs(price), 1e-6) < 0.0005:
                    prev_close = closes[-2]
                else:
                    prev_close = closes[-1]

            change = price - prev_close
            change_pct = (change / prev_close * 100.0) if prev_close else 0.0

            week_base = closes[-6] if len(closes) >= 6 else closes[0]
            week_pct = ((price - week_base) / week_base * 100.0) if week_base else 0.0

            mom_base = closes[-22] if len(closes) >= 22 else closes[0]
            mom_pct = ((price - mom_base) / mom_base * 100.0) if mom_base else 0.0

            valid_highs = [float(h) for h in raw_highs if h is not None]
            valid_lows = [float(lo) for lo in raw_lows if lo is not None]
            high52w = float(meta.get("fiftyTwoWeekHigh") or (max(valid_highs) if valid_highs else max(closes)))
            low52w = float(meta.get("fiftyTwoWeekLow") or (min(valid_lows) if valid_lows else min(closes)))

            last_date = None
            if valid_ts:
                last_date = dt.datetime.fromtimestamp(valid_ts[-1], TZ_TAIPEI).strftime("%Y-%m-%d")

            digits = 3 if price < 5 else 2
            return {
                "price": round_num(price, digits),
                "prevClose": round_num(prev_close, digits),
                "change": round_num(change, digits),
                "changePct": round_num(change_pct, 2),
                "weekPct": round_num(week_pct, 2),
                "momPct": round_num(mom_pct, 2),
                "ma5": round_num(calc_sma(closes, 5), digits),
                "ma20": round_num(calc_sma(closes, 20), digits),
                "ma60": round_num(calc_sma(closes, 60), digits),
                "ma240": round_num(calc_sma(closes, 240), digits),
                "rsi14": round_num(calc_rsi(closes, 14), 1),
                "high52w": round_num(high52w, digits),
                "low52w": round_num(low52w, digits),
                "sparkline": [round_num(v, digits) for v in closes[-20:]],
                "lastDate": last_date,
            }
        except Exception as exc:
            print(f"[yahoo] {symbol} via {host} failed: {exc}")
            time.sleep(0.2)
    return None


def parse_tw_number(text: str) -> float | None:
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
    out: dict[str, Any] = {}
    # 1. Institutional investors spot (BFI82U)
    try:
        data = http_get_json("https://www.twse.com.tw/rwd/zh/fund/BFI82U?response=json", timeout=15)
        if data.get("stat") == "OK" and data.get("data"):
            foreign = 0.0
            trust = 0.0
            dealer = 0.0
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
                raw_date = str(data.get("date") or "")
                if len(raw_date) == 8 and raw_date.isdigit():
                    out["date"] = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:8]}"
    except Exception as exc:
        print(f"[twse BFI82U] failed: {exc}")

    # 2. Daily turnover (FMTQIK)
    try:
        data = http_get_json("https://www.twse.com.tw/rwd/zh/afterTrading/FMTQIK?response=json", timeout=15)
        if data.get("stat") == "OK" and data.get("data"):
            last_row = data["data"][-1]
            # Row: [日期, 成交股數, 成交金額, 成交筆數, 發行量加權股價指數, 漲跌點數]
            turnover = parse_tw_number(last_row[2]) if len(last_row) > 2 else None
            if turnover and turnover > 0:
                out["volumeBillion"] = round(turnover / 1e8, 2)
    except Exception as exc:
        print(f"[twse FMTQIK] failed: {exc}")

    # 3. Margin trading balance (MI_MARGN)
    try:
        data = http_get_json("https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN?selectType=MS&response=json", timeout=15)
        tables = data.get("tables") or []
        for tbl in tables:
            for row in tbl.get("data") or []:
                if row and "融資金額" in str(row[0]):
                    prev_bal = parse_tw_number(row[4]) if len(row) > 4 else None
                    curr_bal = parse_tw_number(row[5]) if len(row) > 5 else None
                    if curr_bal is not None:
                        # Values are in 仟元 -> divide by 1e5 to get 億元
                        out["marginBalanceBillion"] = round(curr_bal / 1e5, 2)
                        if prev_bal is not None:
                            out["marginChangeBillion"] = round((curr_bal - prev_bal) / 1e5, 2)
                    break
    except Exception as exc:
        print(f"[twse MI_MARGN] failed: {exc}")

    return out


def fetch_taifex_futures() -> int | None:
    url = "https://openapi.taifex.com.tw/v1/MarketDataOfMajorInstitutionalTradersDetailsOfFuturesContractsBytheDate"
    try:
        rows = http_get_json(url, timeout=15)
        if not isinstance(rows, list):
            return None
        for row in rows:
            # Handle official TAIFEX OpenAPI field names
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
                    return int(round(val))
    except Exception as exc:
        print(f"[taifex] failed: {exc}")
    return None


def fetch_google_news() -> list[dict[str, str]]:
    queries = [
        ("台股", "台股 OR 台積電 OR 聯發科 OR 外資台指期"),
        ("美股", "費城半導體 OR 輝達 OR Alphabet OR 美債殖利率"),
    ]
    seen_titles: set[str] = set()
    items: list[dict[str, str]] = []

    for tag, q in queries:
        encoded = urllib.parse.quote(q)
        url = f"https://news.google.com/rss/search?q={encoded}&hl=zh-TW&gl=TW&ceid=TW:zh-Hant"
        try:
            raw = http_get(url, timeout=12)
            root = ET.fromstring(raw)
            count = 0
            for item in root.findall("./channel/item"):
                title_raw = (item.findtext("title") or "").strip()
                link = (item.findtext("link") or "").strip()
                pub_raw = (item.findtext("pubDate") or "").strip()
                source_el = item.find("source")
                source = (source_el.text or "").strip() if source_el is not None else "財經新聞"

                # Clean trailing " - Source" from Google News titles
                title = re.sub(r"\s+-\s+[^-]+$", "", title_raw).strip()
                if not title or title in seen_titles:
                    continue
                seen_titles.add(title)

                pub_str = ""
                if pub_raw:
                    try:
                        parsed_dt = dt.datetime.strptime(pub_raw[:25], "%a, %d %b %Y %H:%M:%S")
                        pub_str = parsed_dt.strftime("%m/%d %H:%M")
                    except Exception:
                        pub_str = pub_raw[:16]

                items.append(
                    {
                        "title": title,
                        "source": source or "財經快訊",
                        "published": pub_str or "最新",
                        "tag": tag,
                        "link": link,
                    }
                )
                count += 1
                if count >= 4:
                    break
        except Exception as exc:
            print(f"[news {tag}] failed: {exc}")
    return items


def build_daily_signals(data: dict[str, Any]) -> dict[str, Any]:
    idx_map = {i.get("symbol"): i for i in data.get("indices", [])}
    twii = idx_map.get("^TWII") or {}
    sox = idx_map.get("^SOX") or {}
    ixic = idx_map.get("^IXIC") or {}
    spx = idx_map.get("^GSPC") or {}
    tnx = idx_map.get("^TNX") or {}
    fx = data.get("fx") or {}
    tw = data.get("taiwan") or {}
    chips = tw.get("chips") or {}

    tw_p = float(twii.get("price") or 0)
    tw_ma5 = float(twii.get("ma5") or 0)
    tw_ma20 = float(twii.get("ma20") or 0)
    tw_ma60 = float(twii.get("ma60") or 0)
    tw_ma240 = float(twii.get("ma240") or 0)
    tw_rsi = twii.get("rsi14")

    # 1. Market regime & technical verdict
    if tw_p and tw_ma20 and tw_ma60 and tw_p >= tw_ma20 and tw_p >= tw_ma60:
        mkt_badge = "站穩月季線・偏多格局"
        mkt_tone = "core"
        mkt_stance = "台股重回月季線之上，多頭動能延續；維持核心持股並依紀律分批配置，留意短線乖離過大標的。"
    elif tw_p and tw_ma240 and tw_p >= tw_ma240 * 0.985 and (not tw_ma20 or tw_p < tw_ma20):
        mkt_badge = "年線築底反彈・尚未翻多"
        mkt_tone = "watch"
        mkt_stance = "指數於年線附近築底、距月線仍有反壓；以「核心分批＋逢彈汰弱減碼」為主，切忌追高或重壓槓桿。"
    elif tw_p and tw_ma240 and tw_p < tw_ma240 * 0.985:
        mkt_badge = "跌破年線・防禦優先"
        mkt_tone = "trim"
        mkt_stance = "加權指數失守年線，短線波動偏高；優先保留現金與降槓桿，僅對優質核心指數分批低接。"
    else:
        mkt_badge = "區間震盪整理"
        mkt_tone = "watch"
        mkt_stance = "指數進入均線糾結震盪區，留意量能與外資動向，維持核心配置並控管高波動部位。"

    tw_gap_20 = ((tw_p - tw_ma20) / tw_ma20 * 100.0) if (tw_p and tw_ma20) else 0.0
    tw_gap_240 = ((tw_p - tw_ma240) / tw_ma240 * 100.0) if (tw_p and tw_ma240) else 0.0
    tw_line = (
        f"加權收 {tw_p:,.0f}（日 {float(twii.get('changePct') or 0):+.2f}%、週 {float(twii.get('weekPct') or 0):+.2f}%），"
        f"{'站上' if tw_p >= tw_ma5 else '跌破'} 5MA({tw_ma5:,.0f})、距月線 {tw_gap_20:+.1f}%、距年線 {tw_gap_240:+.1f}%，"
        f"RSI(14)={tw_rsi if tw_rsi is not None else '--'}。"
    )

    sox_chg = float(sox.get("changePct") or 0)
    ixic_chg = float(ixic.get("changePct") or 0)
    spx_chg = float(spx.get("changePct") or 0)
    us_mood = "費半領漲強彈" if sox_chg >= 2.0 else ("科技股偏強" if ixic_chg >= 0.5 else ("美股承壓回檔" if spx_chg <= -0.8 else "美股高檔震盪"))
    us_line = (
        f"{us_mood}：費半 {sox_chg:+.2f}%、那指 {ixic_chg:+.2f}%、標普 {spx_chg:+.2f}%；"
        f"{'半導體估值修復有助台股開盤支撐，但仍須觀察續航力。' if sox_chg > 0 else '留意美科技股回檔對台股權值股的連動壓力。'}"
    )

    # 2. Institutional chips verdict
    f_spot = float(chips.get("foreignSpotBillion") or 0)
    t_spot = float(chips.get("trustSpotBillion") or 0)
    d_spot = float(chips.get("dealerSpotBillion") or 0)
    f_fut = int(chips.get("foreignFuturesNet") or 0)
    m_chg = float(chips.get("marginChangeBillion") or 0)

    if f_spot < 0 and f_fut <= -50000:
        chips_badge = "外資現期偏空・內資護盤" if t_spot > 0 else "外資現期雙空警戒"
        chips_tone = "trim" if t_spot <= 0 else "watch"
    elif f_spot > 50 and f_fut > -30000:
        chips_badge = "外資回補・籌碼轉佳"
        chips_tone = "core"
    else:
        chips_badge = "土洋對作・籌碼換手"
        chips_tone = "watch"

    chips_summary = (
        f"外資現貨 {f_spot:+.1f} 億、台指期未平倉淨額 {f_fut:+,d} 口；"
        f"投信 {t_spot:+.1f} 億、自營 {d_spot:+.1f} 億；上市融資 {m_chg:+.1f} 億。"
        + (
            "外資期貨空單仍處高檔，未明顯回補前反彈宜逢高調節弱勢股，跟隨投信聚焦權值核心。"
            if f_fut <= -40000
            else "外資空單壓力相對可控，留意現貨量能是否配合突破均線。"
        )
    )

    # 3. Macro verdict
    tnx_p = float(tnx.get("price") or 0)
    usd_twd = float(fx.get("USD_TWD") or 0)
    usd_jpy = float(fx.get("USD_JPY") or 0)
    if tnx_p >= 4.7:
        macro_badge = "高利率壓抑・緊盯央行"
        macro_tone = "warning"
    elif tnx_p >= 4.2:
        macro_badge = "利率中性偏高・留意通膨"
        macro_tone = "watch"
    else:
        macro_badge = "殖利率回落・有利風險資產"
        macro_tone = "core"

    macro_summary = (
        f"美債 10Y 殖利率 {tnx_p:.2f}%、USD/TWD {usd_twd:.2f}、USD/JPY {usd_jpy:.1f}。"
        + (
            "高殖利率持續壓抑長債與壽險／高槓桿營建估值，12 月密集迎來 Fed、台灣央行與日銀利率會議，資金配置宜重質不重槓桿。"
            if tnx_p >= 4.5
            else "債息壓力趨緩有利成長股估值修復，仍須留意匯率與央行政策節奏。"
        )
    )

    return {
        "market": {
            "badge": mkt_badge,
            "tone": mkt_tone,
            "stance": mkt_stance,
            "twLine": tw_line,
            "usLine": us_line,
        },
        "chips": {
            "badge": chips_badge,
            "tone": chips_tone,
            "summary": chips_summary,
        },
        "macro": {
            "badge": macro_badge,
            "tone": macro_tone,
            "summary": macro_summary,
        },
    }


def main() -> None:
    if not DATA_PATH.exists():
        raise FileNotFoundError(f"Seed file missing: {DATA_PATH}")

    data = json.loads(DATA_PATH.read_text(encoding="utf-8"))
    now_tw = dt.datetime.now(TZ_TAIPEI)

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

    # 2. Indices
    for idx_obj in data.get("indices", []):
        sym = idx_obj["symbol"]
        yahoo_total += 1
        rng = "1y" if sym == "^TWII" else "6mo"
        res = fetch_yahoo_chart(sym, rng)
        if res and res["price"] is not None:
            yahoo_ok += 1
            for field in (
                "price", "change", "changePct", "weekPct",
                "ma5", "ma20", "ma60", "ma240", "rsi14",
                "high52w", "low52w", "sparkline",
            ):
                if res.get(field) is not None:
                    idx_obj[field] = res[field]
            if sym == "^TWII" and res.get("ma240"):
                data["taiwan"]["keyLevels"]["annualMa"] = round(res["ma240"])
            if sym == "^TWII" and res.get("ma20"):
                data["taiwan"]["keyLevels"]["monthMa"] = round(res["ma20"])
            if sym == "^TWII" and res.get("lastDate"):
                data["taiwan"]["date"] = res["lastDate"]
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
                "ma5", "ma20", "ma60", "rsi14", "high52w", "low52w", "sparkline",
            ):
                if res.get(field) is not None:
                    stk[field] = res[field]
        time.sleep(0.25)

    # 4. TWSE Institutional Chips & Margin
    twse_res = fetch_twse_chips()
    if twse_res:
        if "date" in twse_res:
            data["taiwan"]["date"] = twse_res["date"]
        if "volumeBillion" in twse_res:
            data["taiwan"]["volumeBillion"] = twse_res["volumeBillion"]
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

    # 5. TAIFEX Foreign TX Futures Net OI
    tx_net = fetch_taifex_futures()
    if tx_net is not None:
        data["taiwan"]["chips"]["foreignFuturesNet"] = tx_net

    # 6. Google News RSS
    news_items = fetch_google_news()
    if news_items:
        data["news"] = news_items

    # 7. Auto-synthesize live market / chips / macro signals for Command Brief
    data["dailySignals"] = build_daily_signals(data)

    # Update status metadata only when at least one upstream source succeeded
    any_live = (yahoo_ok > 0) or bool(twse_res) or (tx_net is not None) or bool(news_items)
    data["sourceStatus"] = {
        "yahoo": f"ok ({yahoo_ok}/{yahoo_total})" if yahoo_ok else "fallback",
        "twse": "ok" if twse_res else "fallback",
        "taifex": "ok" if tx_net is not None else "fallback",
        "news": f"ok ({len(news_items)})" if news_items else "fallback",
    }
    if any_live:
        data["updatedAt"] = now_tw.isoformat(timespec="seconds")
        data["updatedAtTaipei"] = now_tw.strftime("%Y/%m/%d %H:%M 台北時間")

    DATA_PATH.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"Done. Source status: {data['sourceStatus']}")


if __name__ == "__main__":
    main()
