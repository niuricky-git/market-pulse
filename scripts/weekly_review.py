#!/usr/bin/env python3
"""
Automated Weekly Strict Reviewer for Market Pulse (GitHub Actions scheduled audit).
Zero external dependencies (Python 3 standard library only).

Runs every Saturday 09:00 Taipei Time (after Friday TW+US closes & weekly confirm)
to inspect:
  1. Pipeline & Data Health (freshness, sourceStatus, stale/anomaly stocks, alert_state).
  2. Weekly Confirmed Regime Summary (TW & US confirmed vs preview, 4-dim scores, macro/chips).
  3. Content Rot & Event Radar Audit (upcoming macro events count, stale hardcoded dates/levels).
  4. Stock Trigger & Strategy Drift Audit (drifted triggers, missing schema, sell-queue reminder).
  5. Notification Channel & Security Hygiene Audit (missing secrets, plaintext leaks, public PII).

Outputs:
  - Full structured Markdown review report (--report-out)
  - Public-safe sanitized summary for GitHub Actions Job Summary (--summary-out)
  - Private dual-channel delivery via Gmail HTML email + ntfy mobile push (reusing send_alerts.py)
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import pathlib
import re
import smtplib
import sys
import urllib.request
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parent.parent
DATA_PATH = ROOT / "data" / "market_data.json"
STATE_PATH = ROOT / "data" / "alert_state.json"
VAULT_PATH = ROOT / "data" / "vault.enc.json"
INDEX_PATH = ROOT / "index.html"
TZ_TAIPEI = dt.timezone(dt.timedelta(hours=8))

DASHBOARD_URL = os.environ.get(
    "MARKET_PULSE_URL", "https://niuricky-git.github.io/market-pulse/"
)

# Keywords indicating auto-rolling routine events (distinguished from manual FOMC/CPI/earnings)
AUTO_EVENT_HINTS = ("上市櫃營收公布截止", "台指期＆選擇權結算日", "四巫日")
# Patterns that must never be committed to repo
FORBIDDEN_PLAINTEXT_PATTERNS = (".env", ".env.local", ".env.production", "vault.plain.json")
VAULT_PLAINTEXT_KEYS = ("holdings", "cashAccounts", "realEstate", "debts", "personalPlaybook")


def _extract_stale_mmdd(text: str, today: dt.date, max_age_days: int = 14) -> list[str]:
    """Find MM/DD references inside static commentary that are > max_age_days in the past."""
    stale: list[str] = []
    for m in re.finditer(r"(?<!\d)(\d{1,2})/(\d{1,2})(?!\d)", text or ""):
        mo, dy = int(m.group(1)), int(m.group(2))
        if not (1 <= mo <= 12 and 1 <= dy <= 31):
            continue
        # Resolve closest calendar date across year boundary (e.g. Dec vs Jan)
        candidates: list[dt.date] = []
        for yr in (today.year - 1, today.year, today.year + 1):
            try:
                candidates.append(dt.date(yr, mo, dy))
            except ValueError:
                continue
        if not candidates:
            continue
        nearest = min(candidates, key=lambda d: abs((today - d).days))
        age = (today - nearest).days
        if age > max_age_days and age < 180:
            stale.append(f"{mo}/{dy} ({age}天前)")
    return stale


def run_audit(
    root: pathlib.Path = ROOT,
    now_tw: dt.datetime | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Execute the 5-dimension strict weekly audit and return structured findings + summary."""
    now = now_tw or dt.datetime.now(TZ_TAIPEI)
    today = now.date()
    env_map = env if env is not None else dict(os.environ)

    findings: list[dict[str, str]] = []

    def add_finding(sev: str, area: str, title: str, detail: str, action: str) -> None:
        findings.append(
            {
                "severity": sev,  # P0 | P1 | P2 | INFO
                "area": area,
                "title": title,
                "detail": detail,
                "action": action,
            }
        )

    data_path = root / "data" / "market_data.json"
    state_path = root / "data" / "alert_state.json"
    vault_path = root / "data" / "vault.enc.json"
    index_path = root / "index.html"

    # Load JSONs safely
    data: dict[str, Any] = {}
    state: dict[str, Any] = {}
    if not data_path.exists():
        add_finding("P0", "資料管線", "缺少 data/market_data.json", "核心行情檔遺失。", "立即執行 fetch_market_data.py 修復。")
    else:
        try:
            data = json.loads(data_path.read_text(encoding="utf-8"))
        except Exception as exc:
            add_finding("P0", "資料管線", "market_data.json 解析失敗", str(exc), "修復損毀的 JSON 檔。")

    if state_path.exists():
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except Exception as exc:
            add_finding("P1", "資料管線", "alert_state.json 解析失敗", str(exc), "修復或重建 alert_state.json。")
    else:
        add_finding("P1", "資料管線", "缺少 data/alert_state.json", "警報去重與冷卻狀態檔不存在。", "執行一次 fetch_market_data.py 產生狀態檔。")

    # =========================================================================
    # 1. Pipeline & Data Health Audit
    # =========================================================================
    health = data.get("dataHealth") or {}
    src = data.get("sourceStatus") or {}
    updated_iso = str(data.get("updatedAt") or "")
    age_hours: float | None = None
    if updated_iso:
        try:
            upd_dt = dt.datetime.fromisoformat(updated_iso)
            if upd_dt.tzinfo is None:
                upd_dt = upd_dt.replace(tzinfo=TZ_TAIPEI)
            age_hours = (now - upd_dt.astimezone(TZ_TAIPEI)).total_seconds() / 3600.0
            if age_hours > 48.0:
                add_finding(
                    "P1",
                    "資料管線",
                    f"行情資料已超過 {age_hours:.0f} 小時未更新",
                    f"最後更新時間：{data.get('updatedAtTaipei', updated_iso)}。可能排程失敗或 GitHub Actions 被停用。",
                    "檢查 GitHub Actions 的 Update Market Data & Deploy Pages 執行紀錄。",
                )
        except ValueError:
            add_finding("P2", "資料管線", "updatedAt 時間格式異常", updated_iso, "確認 fetch_market_data.py 輸出格式。")

    h_status = health.get("status", "unknown")
    if h_status == "circuit_breaker":
        add_finding(
            "P0",
            "資料健康",
            "資料異常熔斷啟動中",
            "；".join(health.get("issues") or ["核心資料源異常"]),
            "排查 Yahoo / TWSE / TAIFEX 連線與格式變動。",
        )
    elif h_status == "degraded":
        add_finding(
            "P2",
            "資料健康",
            "部分行情來源處於降級／延遲狀態",
            "；".join(health.get("issues") or []),
            "確認是否為單一標的停更或非同步時段造成。",
        )

    if health.get("staleStocks"):
        syms = "、".join(f"{x['symbol']}({x['lastDate']})" for x in health["staleStocks"])
        add_finding(
            "P1",
            "資料健康",
            f"有 {len(health['staleStocks'])} 檔追蹤標的報價停更逾 3 日",
            f"異常清單：{syms}",
            "檢查是否更名、下市、換代碼或 Yahoo Finance 斷線。",
        )

    if health.get("anomalyStocks"):
        syms = "、".join(f"{x['symbol']}({x['changePct']:+.1f}%)" for x in health["anomalyStocks"])
        add_finding(
            "P1",
            "資料健康",
            "偵測疑似拆併股／除權息／報價異常",
            f"清單：{syms}",
            "核實是否發生反分割（如 2x ETF）並同步校正 alertTriggers 價位。",
        )

    for k in ("yahoo", "twse", "taifex", "news"):
        val = str(src.get(k, ""))
        if val == "fallback" or not val:
            add_finding(
                "P2",
                "資料健康",
                f"資料源 {k.upper()} 目前為 fallback",
                f"sourceStatus.{k} = {val or 'missing'}",
                "檢查該 API 端點格式是否改版。",
            )

    # =========================================================================
    # 2. Content Rot & Event Calendar Audit
    # =========================================================================
    events = data.get("events") or []
    upcoming_30d = []
    manual_high_30d = []
    for ev in events:
        ev_d_str = ev.get("date")
        if not ev_d_str:
            continue
        try:
            d_ev = dt.date.fromisoformat(ev_d_str)
        except ValueError:
            continue
        diff = (d_ev - today).days
        if 0 <= diff <= 30:
            upcoming_30d.append(ev)
            title = str(ev.get("title") or "")
            if ev.get("impact") == "high" and not any(h in title for h in AUTO_EVENT_HINTS):
                manual_high_30d.append(ev)

    if len(upcoming_30d) == 0:
        add_finding(
            "P1",
            "事件雷達",
            "未來 30 天內已無任何排定市場事件",
            "events 陣列將完全過期，事件提醒功能停擺。",
            "補充未來 1–3 個月 FOMC、CPI、非農、央行與重要財報日程。",
        )
    elif len(manual_high_30d) < 2:
        add_finding(
            "P2",
            "事件雷達",
            f"未來 30 天人工重大總經／財報事件僅剩 {len(manual_high_30d)} 件",
            f"（未來 30 天總事件 {len(upcoming_30d)} 件，其餘多為自動滾動例行結算／營收日）",
            "更新下一輪 FOMC、美國 CPI/NFP、台灣央行、BoJ 及關鍵持股財報日。",
        )

    # Check static commentary for stale dates (>14d old) or drifted MA numbers
    stale_copy_hits: list[str] = []
    tw_chips = (data.get("taiwan") or {}).get("chips") or {}
    for field_name in ("techSummary", "foreignStreakNote", "futuresNote"):
        hits = _extract_stale_mmdd(str(tw_chips.get(field_name) or ""), today)
        if hits:
            stale_copy_hits.append(f"taiwan.chips.{field_name}: {', '.join(hits[:2])}")

    # Check if techSummary mentions hardcoded annual MA far from live ma240
    twii = next((i for i in (data.get("indices") or []) if i.get("symbol") == "^TWII"), {})
    live_ma240 = float(twii.get("ma240") or 0)
    tech_sum = str(tw_chips.get("techSummary") or "")
    m_ma = re.search(r"年線[（(]約?\s*([0-9,]+)", tech_sum)
    if m_ma and live_ma240 > 0:
        txt_ma = float(m_ma.group(1).replace(",", ""))
        drift_pct = abs(txt_ma - live_ma240) / live_ma240 * 100.0
        if drift_pct >= 1.0:
            stale_copy_hits.append(
                f"techSummary 寫年線 {txt_ma:,.0f} vs 實際 {live_ma240:,.0f}（落差 {drift_pct:.1f}%）"
            )

    for idx_obj in data.get("indices") or []:
        hits = _extract_stale_mmdd(str(idx_obj.get("note") or ""), today)
        if hits:
            stale_copy_hits.append(f"{idx_obj.get('short')}.note: {', '.join(hits[:2])}")

    for mb in data.get("macroBriefs") or []:
        hits = _extract_stale_mmdd(str(mb.get("body") or "") + " " + str(mb.get("title") or ""), today)
        if hits:
            stale_copy_hits.append(f"macroBrief({mb.get('tag')}): {', '.join(hits[:2])}")

    for stk in data.get("stocks") or []:
        s_txt = " ".join(
            [
                str(stk.get("techNote") or ""),
                str(stk.get("chipsNote") or ""),
                str((stk.get("strategy") or {}).get("nextStep") or ""),
            ]
        )
        hits = _extract_stale_mmdd(s_txt, today)
        if hits:
            stale_copy_hits.append(f"{stk.get('displayCode')}: {', '.join(hits[:2])}")

    if stale_copy_hits:
        add_finding(
            "P2",
            "內容保鮮",
            f"偵測 {len(stale_copy_hits)} 處人工靜態評論已過時（超過 14 天或點位偏離）",
            "範例：" + "；".join(stale_copy_hits[:5]) + ("…" if len(stale_copy_hits) > 5 else ""),
            "每 2–4 週由 AI 協助批次刷新 macroBriefs、taiwan.chips 與個股評論文字。",
        )

    # =========================================================================
    # 3. Stock Trigger & Strategy Drift Audit
    # =========================================================================
    drifted_triggers: list[str] = []
    missing_explicit_sig: list[str] = []
    sell_queue: list[str] = []
    buy_queue: list[str] = []

    for stk in data.get("stocks") or []:
        code = str(stk.get("displayCode") or stk.get("symbol") or "")
        name = str(stk.get("name") or "")
        price = float(stk.get("price") or 0)
        strat = stk.get("strategy") or {}
        sig_key = str(strat.get("signalKey") or strat.get("baseSignal") or "hold_wait")
        tr = strat.get("alertTriggers") or {}
        above = tr.get("above")
        below = tr.get("below")

        if tr and ("aboveSignal" not in tr or "belowSignal" not in tr):
            missing_explicit_sig.append(code)

        if above is not None and below is not None and float(below) >= float(above):
            drifted_triggers.append(f"{code} 觸發區間倒掛(below={below} >= above={above})")
        elif price > 0:
            if above is not None and price >= float(above) * 1.15:
                pct = (price / float(above) - 1.0) * 100.0
                drifted_triggers.append(f"{code} 現價 {price} 超越上檔 {above} 達 +{pct:.0f}%")
            elif below is not None and price <= float(below) * 0.85:
                pct = (1.0 - price / float(below)) * 100.0
                drifted_triggers.append(f"{code} 現價 {price} 跌破下檔 {below} 達 -{pct:.0f}%")

        if sig_key in ("strong_sell", "sell", "trim_bounce"):
            sell_queue.append(f"{code} {name}（{strat.get('signalLabel', sig_key)}｜現 {price}）")
        elif sig_key in ("strong_buy", "buy"):
            buy_queue.append(f"{code} {name}（{strat.get('signalLabel', sig_key)}｜現 {price}）")

    if drifted_triggers:
        add_finding(
            "P2",
            "個股策略",
            f"有 {len(drifted_triggers)} 檔個股觸發價已顯著偏離現價（>15%）",
            "；".join(drifted_triggers[:6]),
            "重新校準對應個股之 alertTriggers 與 levels 目標區間。",
        )

    if missing_explicit_sig:
        add_finding(
            "P2",
            "個股策略",
            f"有 {len(missing_explicit_sig)} 檔個股缺少結構化 aboveSignal/belowSignal",
            "標的：" + "、".join(missing_explicit_sig[:8]),
            "補齊 alertTriggers.aboveSignal / belowSignal 避免退回字詞比對。",
        )

    # =========================================================================
    # 4. Alert Channels & Security Hygiene Audit
    # =========================================================================
    gmail_user = env_map.get("GMAIL_USER", "").strip()
    gmail_pw = env_map.get("GMAIL_APP_PASSWORD", "").strip()
    ntfy_topic = env_map.get("NTFY_TOPIC", "").strip()

    if gmail_user and not gmail_pw:
        add_finding(
            "P1",
            "通知通道",
            "Gmail 警報通道尚未完成設定（缺 GMAIL_APP_PASSWORD）",
            "已設定 GMAIL_USER 但缺少 16 碼 Google App Password，Gmail 通知目前皆會略過。",
            "至 GitHub Repo Secrets 補設 GMAIL_APP_PASSWORD 並跑一次 send_test_alert 驗證。",
        )
    elif not gmail_user and not ntfy_topic:
        add_finding(
            "P1",
            "通知通道",
            "尚未設定任何主動推播通道（Gmail 與 ntfy 皆為空）",
            "若只於本機跑 --dry-run 可忽略；若在 GitHub Actions 執行代表無法主動通知。",
            "至少設定 NTFY_TOPIC 或完整的 Gmail SMTP Secrets。",
        )

    # Plaintext leak scan
    leaked_files: list[str] = []
    for p in root.rglob("*"):
        if ".git" in p.parts or "node_modules" in p.parts:
            continue
        if p.is_file() and (p.name in FORBIDDEN_PLAINTEXT_PATTERNS or p.name.endswith(".plain.json")):
            leaked_files.append(str(p.relative_to(root)))
    if leaked_files:
        add_finding(
            "P0",
            "資安守衛",
            "偵測到不應存在於倉庫內的明文／機密檔案！",
            "檔案：" + "、".join(leaked_files),
            "立即刪除檔案並清理 Git 歷史與輪換受影響憑證！",
        )

    # Vault integrity check
    if vault_path.exists():
        try:
            v_obj = json.loads(vault_path.read_text(encoding="utf-8"))
            if any(k in v_obj for k in VAULT_PLAINTEXT_KEYS):
                add_finding("P0", "資安守衛", "vault.enc.json 含有明文個人資產欄位！", "偵測到未加密 schema 鍵值。", "立即移除並重新以 AES-256-GCM 加密。")
            elif v_obj.get("cipher") != "AES-256-GCM" or int(v_obj.get("iterations") or 0) < 200000:
                add_finding("P1", "資安守衛", "vault.enc.json 加密參數弱於標準", f"cipher={v_obj.get('cipher')}, iter={v_obj.get('iterations')}", "重新以 AES-256-GCM + >=200k 迭代加密。")
        except Exception as exc:
            add_finding("P1", "資安守衛", "vault.enc.json 格式損毀", str(exc), "驗證或重新匯出加密帳本。")

    # Public repo exposure check
    repo_vis = env_map.get("REPO_VISIBILITY", "").strip().upper()
    if repo_vis == "PUBLIC" and index_path.exists():
        idx_txt = index_path.read_text(encoding="utf-8", errors="ignore")
        pii_hits = []
        if "6 位數" in idx_txt:
            pii_hits.append("宣告 6 位數 PIN（可離線暴力破解）")
        if "GSU" in idx_txt:
            pii_hits.append("含雇主識別字詞 GSU")
        if "mail.google.com/mail/#search" in idx_txt:
            pii_hits.append("公開 Gmail PIN 備忘搜尋主旨")
        if pii_hits:
            add_finding(
                "P0",
                "資安守衛",
                "倉庫仍為 PUBLIC 且含可離線破解 PIN／去匿名化特徵",
                "檢出：" + "；".join(pii_hits),
                "依方案 A 遷移至全新 Private Repo + Cloudflare Pages + Access，並刪除舊公開倉庫。",
            )

    # Sort findings strictly by severity (P0 -> P1 -> P2 -> INFO)
    sev_order = {"P0": 0, "P1": 1, "P2": 2, "INFO": 3}
    findings.sort(key=lambda f: sev_order.get(f["severity"], 9))

    # =========================================================================
    # 5. Weekly Strategy Snapshot
    # =========================================================================
    mkt = (data.get("dailySignals") or {}).get("market") or {}
    tw_sig = mkt.get("twSignal") or {}
    conf_tw = mkt.get("confirmedTwSignal") or tw_sig
    us_sig = mkt.get("usSignal") or {}
    conf_us = mkt.get("confirmedUsSignal") or us_sig
    macro = (data.get("dailySignals") or {}).get("macro") or {}
    tw_sec = data.get("taiwan") or {}

    counts = {s: sum(1 for f in findings if f["severity"] == s) for s in ("P0", "P1", "P2")}
    if counts["P0"] > 0:
        grade = "🔴 ACTION REQUIRED（含 P0 項目）"
    elif counts["P1"] > 0:
        grade = "🟠 NEEDS ATTENTION（含 P1 項目）"
    elif counts["P2"] > 0:
        grade = "🟡 REVIEW RECOMMENDED（含 P2 項目）"
    else:
        grade = "🟢 ALL HEALTHY（全項綠燈）"

    eff_score = mkt.get("effectiveScore")
    if eff_score is None:
        eff_score = mkt.get("rawScore")
    eff_score_str = f"{eff_score:+d}" if isinstance(eff_score, int) else "--"
    tnx_shock = macro.get("tnxShockBps")
    tnx_shock_str = f"{tnx_shock:+d}" if isinstance(tnx_shock, int) else "--"

    snapshot = {
        "reviewedAtTaipei": now.strftime("%Y/%m/%d %H:%M 台北時間"),
        "grade": grade,
        "counts": counts,
        "dataHealthStatus": h_status,
        "updatedAtTaipei": data.get("updatedAtTaipei", "--"),
        "twConfirmedLabel": conf_tw.get("signalLabel", "--"),
        "twLiveLabel": tw_sig.get("signalLabel", "--"),
        "twEquityPct": tw_sig.get("suggestedEquityPct", "--"),
        "usConfirmedLabel": conf_us.get("signalLabel", "--"),
        "usLiveLabel": us_sig.get("signalLabel", "--"),
        "usEquityPct": us_sig.get("suggestedEquityPct", "--"),
        "effectiveScore": eff_score_str,
        "rawScore": mkt.get("rawScore"),
        "twLine": mkt.get("twLine", ""),
        "usLine": mkt.get("usLine", ""),
        "tnxShockBps": tnx_shock_str,
        "chipsDate": tw_sec.get("chipsDate") or tw_sec.get("date") or "--",
        "indexDate": tw_sec.get("indexDate") or tw_sec.get("date") or "--",
        "upcoming30dCount": len(upcoming_30d),
        "manualHigh30dCount": len(manual_high_30d),
        "sellQueue": sell_queue,
        "buyQueue": buy_queue,
        "activeCooldowns": len(state.get("alertCooldowns") or {}),
        "repoVisibility": repo_vis or "UNKNOWN",
        "gmailReady": bool(gmail_user and gmail_pw),
        "ntfyReady": bool(ntfy_topic),
    }

    return {"snapshot": snapshot, "findings": findings}


def render_markdown_report(result: dict[str, Any], sanitized: bool = False) -> str:
    """Render full private report (sanitized=False) or public-safe Job Summary (sanitized=True)."""
    s = result["snapshot"]
    findings = result["findings"]
    c = s["counts"]

    lines = [
        f"# 🔍 Market Pulse 每週自動審查報告",
        "",
        f"- **審查時間**：{s['reviewedAtTaipei']}",
        f"- **綜合評級**：**{s['grade']}**（P0: `{c['P0']}` ｜ P1: `{c['P1']}` ｜ P2: `{c['P2']}`）",
        f"- **資料健康**：`{s['dataHealthStatus']}`（最後更新：{s['updatedAtTaipei']}｜指數日 `{s['indexDate']}`・籌碼日 `{s['chipsDate']}`）",
        f"- **通知通道**：Gmail `{'✅' if s['gmailReady'] else '⚠️ 未完整設定'}` ｜ ntfy `{'✅' if s['ntfyReady'] else '⚠️ 未設定'}`",
        "",
        "## 1. 本週確認盤勢與水位總覽（V3.2）",
        f"- **台股週線確認**：**{s['twConfirmedLabel']}**（即時預覽：{s['twLiveLabel']}｜建議水位 `{s['twEquityPct']}`｜有效分 `{s['effectiveScore']}`）",
        f"- **美股週線確認**：**{s['usConfirmedLabel']}**（即時預覽：{s['usLiveLabel']}｜建議水位 `{s['usEquityPct']}`）",
        f"- **利率衝擊**：美債 10Y 距半年線 `{s['tnxShockBps']} bps`",
        f"- **事件雷達存量**：未來 30 天共 `{s['upcoming30dCount']}` 件（其中人工重大事件 `{s['manualHigh30dCount']}` 件）",
        "",
    ]

    if not sanitized:
        if s["twLine"]:
            lines.append(f"> {s['twLine']}")
        if s["usLine"]:
            lines.append(f"> {s['usLine']}")
        lines.append("")

    lines.append("## 2. 審查發現與待辦清單")
    if not findings:
        lines.append("✅ 本週無任何異常、過期內容或策略漂移項目，維持紀律執行即可。")
    else:
        lines.append("| 嚴重度 | 面向 | 問題標題 | 建議行動 |")
        lines.append("| :---: | :--- | :--- | :--- |")
        for f in findings:
            title_cell = f["title"].replace("|", "｜")
            act_cell = f["action"].replace("|", "｜")
            lines.append(f"| **{f['severity']}** | {f['area']} | {title_cell} | {act_cell} |")
        if not sanitized:
            lines.append("")
            lines.append("### 詳細佐證")
            for f in findings:
                lines.append(f"- **[{f['severity']}｜{f['area']}] {f['title']}**：{f['detail']}")

    if not sanitized:
        lines.append("")
        lines.append("## 3. 個股行動佇列覆核（若已清倉請同步更新清單）")
        lines.append(f"- **賣出／減碼佇列（{len(s['sellQueue'])} 檔）**：" + ("；".join(s["sellQueue"]) if s["sellQueue"] else "無"))
        lines.append(f"- **分批買進佇列（{len(s['buyQueue'])} 檔）**：" + ("；".join(s["buyQueue"]) if s["buyQueue"] else "無"))

    lines.append("")
    return "\n".join(lines)


def build_review_email_html(result: dict[str, Any]) -> str:
    s = result["snapshot"]
    findings = result["findings"]
    c = s["counts"]

    cards = []
    for f in findings:
        sev = f["severity"]
        border = "#e55353" if sev == "P0" else ("#d4a14c" if sev == "P1" else "#4d88cf")
        bg = "#fde8e8" if sev == "P0" else ("#fef3dc" if sev == "P1" else "#e8f1fb")
        fg = "#b91c1c" if sev == "P0" else ("#92600e" if sev == "P1" else "#1d4ed8")
        cards.append(
            f"""
            <div style="border:1px solid #e5e7eb;border-left:4px solid {border};border-radius:10px;padding:12px 14px;margin-bottom:10px;background:#ffffff;">
              <div style="margin-bottom:4px;">
                <span style="display:inline-block;font-size:11px;font-weight:700;padding:2px 7px;border-radius:4px;background:{bg};color:{fg};">
                  {html.escape(sev)}・{html.escape(f['area'])}
                </span>
              </div>
              <div style="font-size:14px;font-weight:700;color:#111827;margin-bottom:4px;">{html.escape(f['title'])}</div>
              <div style="font-size:12.5px;color:#4b5563;line-height:1.5;margin-bottom:4px;">{html.escape(f['detail'])}</div>
              <div style="font-size:12px;color:#0f766e;font-weight:600;">👉 建議：{html.escape(f['action'])}</div>
            </div>
            """
        )

    if not cards:
        cards.append(
            '<div style="padding:14px;border-radius:10px;background:#ecfdf5;color:#065f46;font-size:13px;">✅ 本週系統健康、資料保鮮與策略檢核全數通過，無須調整。</div>'
        )

    sell_txt = "、".join(s["sellQueue"]) if s["sellQueue"] else "無"
    buy_txt = "、".join(s["buyQueue"]) if s["buyQueue"] else "無"

    return f"""
    <div style="font-family:-apple-system,BlinkMacSystemFont,'Noto Sans TC','Inter',sans-serif;max-width:620px;margin:0 auto;padding:20px;background:#f8fafc;color:#111827;">
      <div style="background:#0f172a;color:#f8fafc;border-radius:12px;padding:16px 18px;margin-bottom:16px;">
        <div style="font-size:12px;color:#d4a14c;font-weight:700;letter-spacing:0.04em;">MARKET PULSE 每週定時審查</div>
        <h2 style="margin:4px 0 6px;font-size:18px;color:#ffffff;">{html.escape(s['grade'])}</h2>
        <div style="font-size:12px;color:#cbd5e1;line-height:1.6;">
          P0: <strong>{c['P0']}</strong> ｜ P1: <strong>{c['P1']}</strong> ｜ P2: <strong>{c['P2']}</strong> ｜ 審查：{html.escape(s['reviewedAtTaipei'])}<br/>
          台股確認：<strong style="color:#facc15;">{html.escape(s['twConfirmedLabel'])}</strong>（{html.escape(s['twEquityPct'])}）｜ 美股確認：<strong style="color:#facc15;">{html.escape(s['usConfirmedLabel'])}</strong>（{html.escape(s['usEquityPct'])}）
        </div>
      </div>
      {''.join(cards)}
      <div style="background:#ffffff;border:1px solid #e5e7eb;border-radius:10px;padding:12px 14px;margin-top:12px;font-size:12.5px;color:#374151;line-height:1.6;">
        <div><strong>🔴 賣出／減碼佇列（{len(s['sellQueue'])} 檔，請確認已清倉者是否移除）：</strong>{html.escape(sell_txt)}</div>
        <div style="margin-top:6px;"><strong>🟢 分批買進佇列（{len(s['buyQueue'])} 檔）：</strong>{html.escape(buy_txt)}</div>
      </div>
      <div style="text-align:center;margin-top:18px;">
        <a href="{html.escape(DASHBOARD_URL)}" style="display:inline-block;background:#d4a14c;color:#111827;font-weight:700;font-size:14px;text-decoration:none;padding:11px 22px;border-radius:8px;">
          開啟 Market Pulse 戰情室 →
        </a>
      </div>
    </div>
    """


def dispatch_review_notifications(result: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Send weekly review summary via Gmail SMTP and ntfy. Return (succeeded, failed)."""
    s = result["snapshot"]
    findings = result["findings"]
    c = s["counts"]
    succeeded: list[str] = []
    failed: list[str] = []

    # 1. Gmail
    user = os.environ.get("GMAIL_USER", "").strip()
    app_pw = os.environ.get("GMAIL_APP_PASSWORD", "").strip()
    to_email = os.environ.get("ALERT_TO_EMAIL", "").strip() or user
    if user and not app_pw:
        print("::warning title=Gmail Secret Incomplete::GMAIL_APP_PASSWORD missing; weekly review email skipped.")
    elif user and app_pw:
        try:
            subject = f"🔍 [Market Pulse 週度審查] {s['grade']} (P0:{c['P0']} P1:{c['P1']} P2:{c['P2']})"
            msg = MIMEMultipart("alternative")
            msg["Subject"] = subject
            msg["From"] = f"Market Pulse Reviewer <{user}>"
            msg["To"] = to_email
            msg.attach(MIMEText(render_markdown_report(result, sanitized=False), "plain", "utf-8"))
            msg.attach(MIMEText(build_review_email_html(result), "html", "utf-8"))
            with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=20) as smtp:
                smtp.login(user, app_pw)
                smtp.sendmail(user, [to_email], msg.as_string())
            print("[weekly-review][gmail] Sent successfully.")
            succeeded.append("gmail")
        except Exception as exc:
            print(f"::warning title=Weekly Review Gmail Failed::{exc}")
            print(f"[weekly-review][gmail] Error: {exc}", file=sys.stderr)
            failed.append("gmail")

    # 2. ntfy
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if topic:
        try:
            server = (os.environ.get("NTFY_SERVER") or "").strip().rstrip("/") or "https://ntfy.sh"
            token = os.environ.get("NTFY_TOKEN", "").strip()
            body_lines = [
                f"台股確認：{s['twConfirmedLabel']} ({s['twEquityPct']})｜美股：{s['usConfirmedLabel']}",
                f"體檢統計：P0={c['P0']} / P1={c['P1']} / P2={c['P2']}｜資料：{s['dataHealthStatus']}",
            ]
            for f in findings[:4]:
                body_lines.append(f"[{f['severity']}] {f['title']}")
            if len(findings) > 4:
                body_lines.append(f"…另有 {len(findings) - 4} 項，詳見信箱或 Actions 摘要")
            payload = {
                "topic": topic,
                "title": f"🔍 Market Pulse 每週審查｜P0:{c['P0']} P1:{c['P1']} P2:{c['P2']}",
                "message": "\n".join(body_lines),
                "priority": 4 if c["P0"] > 0 else 3,
                "tags": ["mag", "clipboard"],
                "click": DASHBOARD_URL,
                "actions": [{"action": "view", "label": "開啟戰情室", "url": DASHBOARD_URL, "clear": True}],
            }
            headers = {"Content-Type": "application/json; charset=utf-8"}
            if token:
                headers["Authorization"] = f"Bearer {token}"
            req = urllib.request.Request(
                f"{server}/",
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                status = resp.getcode()
            print(f"[weekly-review][ntfy] Push delivered (HTTP {status}).")
            succeeded.append("ntfy")
        except Exception as exc:
            print(f"::warning title=Weekly Review ntfy Failed::{exc}")
            print(f"[weekly-review][ntfy] Error: {exc}", file=sys.stderr)
            failed.append("ntfy")

    return succeeded, failed


def main() -> None:
    parser = argparse.ArgumentParser(description="Market Pulse Automated Weekly Strict Reviewer")
    parser.add_argument("--report-out", help="Write full Markdown report to path")
    parser.add_argument("--summary-out", help="Write public-safe summary Markdown (e.g. $GITHUB_STEP_SUMMARY)")
    parser.add_argument("--notify", action="store_true", help="Dispatch weekly review via Gmail & ntfy")
    parser.add_argument("--dry-run", action="store_true", help="Print full Markdown report without notifying")
    args = parser.parse_args()

    result = run_audit(ROOT)
    full_md = render_markdown_report(result, sanitized=False)
    safe_md = render_markdown_report(result, sanitized=True)

    if args.report_out:
        pathlib.Path(args.report_out).write_text(full_md, encoding="utf-8")

    if args.summary_out:
        with open(args.summary_out, "a", encoding="utf-8") as fh:
            fh.write(safe_md + "\n")

    if args.dry_run:
        print(full_md)
        return

    s = result["snapshot"]
    c = s["counts"]
    print(
        f"Weekly Review Complete: {s['grade']} | "
        f"P0={c['P0']} P1={c['P1']} P2={c['P2']} | Health={s['dataHealthStatus']}"
    )

    if args.notify:
        succeeded, failed = dispatch_review_notifications(result)
        if failed and not succeeded:
            print("::error::All configured weekly-review notification channels failed.")
            sys.exit(1)


if __name__ == "__main__":
    main()
