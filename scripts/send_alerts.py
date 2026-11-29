#!/usr/bin/env python3
"""
Dual-channel proactive alert dispatcher for Market Pulse (GitHub Actions).
Zero external dependencies (Python 3 standard library only).

Channels (all configured strictly via private GitHub Repository Secrets):
  1. Gmail SMTP:
       GMAIL_USER          — Gmail address used to send
       GMAIL_APP_PASSWORD  — 16-char Google App Password (with 2FA enabled)
       ALERT_TO_EMAIL      — Recipient email (defaults to GMAIL_USER)
  2. Mobile Push via ntfy:
       NTFY_TOPIC          — Private random topic name (subscribe in ntfy iOS/Android app)
       NTFY_SERVER         — Optional custom server (default: https://ntfy.sh)
       NTFY_TOKEN          — Optional Bearer access token if using protected topic

Usage:
  python3 scripts/send_alerts.py
  python3 scripts/send_alerts.py --test
"""

from __future__ import annotations

import argparse
import html
import json
import os
import pathlib
import smtplib
import sys
import urllib.request
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Any

DASHBOARD_URL = os.environ.get(
    "MARKET_PULSE_URL", "https://niuricky-git.github.io/market-pulse/"
)
PENDING_PATH = pathlib.Path(
    os.environ.get("MARKET_PULSE_PENDING_ALERTS", "/tmp/market_pulse_new_alerts.json")
)


def sev_icon(sev: str) -> str:
    if sev == "critical":
        return "🚨"
    if sev == "high":
        return "⚡"
    return "ℹ️"


def build_email_html(
    alerts: list[dict[str, Any]],
    updated_at: str,
    mkt_sig: dict[str, Any],
    is_test: bool,
) -> str:
    rows = []
    for a in alerts:
        sev = a.get("severity", "high")
        border = "#e55353" if sev == "critical" else ("#d4a14c" if sev == "high" else "#4d88cf")
        badge_bg = "#fde8e8" if sev == "critical" else ("#fef3dc" if sev == "high" else "#e8f1fb")
        badge_fg = "#b91c1c" if sev == "critical" else ("#92600e" if sev == "high" else "#1d4ed8")
        link_html = ""
        if a.get("link"):
            link_html = (
                f' <a href="{html.escape(a["link"])}" '
                f'style="color:#a6741e;text-decoration:none;font-weight:600">查看新聞 →</a>'
            )
        rows.append(
            f"""
            <div style="border:1px solid #e5e7eb;border-left:4px solid {border};border-radius:10px;padding:12px 14px;margin-bottom:10px;background:#ffffff;">
              <div style="margin-bottom:4px;">
                <span style="display:inline-block;font-size:11px;font-weight:700;padding:2px 7px;border-radius:4px;background:{badge_bg};color:{badge_fg};">
                  {sev_icon(sev)} {html.escape(a.get("categoryLabel", "訊號"))}
                </span>
                <span style="font-size:11px;color:#6b7280;margin-left:6px;">{html.escape(a.get("time", ""))}</span>
              </div>
              <div style="font-size:14px;font-weight:700;color:#111827;margin-bottom:4px;">
                {html.escape(a.get("title", ""))}
              </div>
              <div style="font-size:12.5px;color:#4b5563;line-height:1.55;">
                {html.escape(a.get("detail", ""))}{link_html}
              </div>
            </div>
            """
        )

    header_tag = "【測試通知】" if is_test else ""
    mkt_label = mkt_sig.get("signalLabel", "--")
    eq_pct = mkt_sig.get("suggestedEquityPct", "--")

    return f"""
    <div style="font-family:-apple-system,BlinkMacSystemFont,'Noto Sans TC','Inter',sans-serif;max-width:600px;margin:0 auto;padding:20px;background:#f8fafc;color:#111827;">
      <div style="background:#0f172a;color:#f8fafc;border-radius:12px;padding:16px 18px;margin-bottom:16px;">
        <div style="font-size:12px;color:#d4a14c;font-weight:700;letter-spacing:0.04em;">MARKET PULSE 主動警報</div>
        <h2 style="margin:4px 0 6px;font-size:18px;color:#ffffff;">{header_tag}偵測到 {len(alerts)} 則重要市場／個股訊號</h2>
        <div style="font-size:12px;color:#cbd5e1;">
          大盤評級：<strong style="color:#facc15;">{html.escape(mkt_label)}</strong>（建議水位 {html.escape(eq_pct)}）｜更新：{html.escape(updated_at)}
        </div>
      </div>
      {''.join(rows)}
      <div style="text-align:center;margin-top:18px;">
        <a href="{html.escape(DASHBOARD_URL)}" style="display:inline-block;background:#d4a14c;color:#111827;font-weight:700;font-size:14px;text-decoration:none;padding:11px 22px;border-radius:8px;">
          開啟 Market Pulse 戰情室 →
        </a>
      </div>
      <p style="font-size:11px;color:#9ca3af;text-align:center;margin-top:14px;">
        由 GitHub Actions 自動偵測發送（僅於評級轉換、關鍵價觸及、重大新聞或大事前夕觸發）。
      </p>
    </div>
    """


def build_plain_text(
    alerts: list[dict[str, Any]], updated_at: str, mkt_sig: dict[str, Any], is_test: bool
) -> str:
    prefix = "[測試] " if is_test else ""
    lines = [
        f"{prefix}Market Pulse 主動警報（{len(alerts)} 則）",
        f"大盤評級：{mkt_sig.get('signalLabel', '--')}（建議水位 {mkt_sig.get('suggestedEquityPct', '--')}）",
        f"更新時間：{updated_at}",
        "",
    ]
    for a in alerts:
        lines.append(f"{sev_icon(a.get('severity', 'high'))} [{a.get('categoryLabel', '')}] {a.get('title', '')}")
        if a.get("detail"):
            lines.append(f"   {a['detail']}")
        lines.append("")
    lines.append(f"戰情室連結：{DASHBOARD_URL}")
    return "\n".join(lines)


def send_gmail(
    alerts: list[dict[str, Any]], updated_at: str, mkt_sig: dict[str, Any], is_test: bool
) -> bool:
    user = os.environ.get("GMAIL_USER", "").strip()
    app_pw = os.environ.get("GMAIL_APP_PASSWORD", "").strip()
    to_email = os.environ.get("ALERT_TO_EMAIL", "").strip() or user
    if not user or not app_pw:
        print("[gmail] Skipped: GMAIL_USER or GMAIL_APP_PASSWORD secret not configured.")
        return False

    has_crit = any(a.get("severity") == "critical" for a in alerts)
    lead_icon = "🚨" if has_crit else "⚡"
    test_tag = "[測試] " if is_test else ""
    first_title = alerts[0].get("title", "")[:32] if alerts else "市場異動"
    subject = f"{lead_icon} {test_tag}[Market Pulse] {len(alerts)} 則訊號：{first_title}"

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = f"Market Pulse <{user}>"
    msg["To"] = to_email
    msg.attach(MIMEText(build_plain_text(alerts, updated_at, mkt_sig, is_test), "plain", "utf-8"))
    msg.attach(MIMEText(build_email_html(alerts, updated_at, mkt_sig, is_test), "html", "utf-8"))

    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=20) as smtp:
        smtp.login(user, app_pw)
        smtp.sendmail(user, [to_email], msg.as_string())
    print(f"[gmail] Sent alert email ({len(alerts)} items) successfully.")
    return True


def send_ntfy(
    alerts: list[dict[str, Any]], updated_at: str, mkt_sig: dict[str, Any], is_test: bool
) -> bool:
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic:
        print("[ntfy] Skipped: NTFY_TOPIC secret not configured.")
        return False

    server = (os.environ.get("NTFY_SERVER") or "").strip().rstrip("/") or "https://ntfy.sh"
    token = os.environ.get("NTFY_TOKEN", "").strip()
    has_crit = any(a.get("severity") == "critical" for a in alerts)
    test_tag = "[測試] " if is_test else ""

    lines = [f"大盤：{mkt_sig.get('signalLabel', '--')}（水位 {mkt_sig.get('suggestedEquityPct', '--')}）"]
    for a in alerts[:5]:
        lines.append(f"{sev_icon(a.get('severity', 'high'))} {a.get('title', '')}")
    if len(alerts) > 5:
        lines.append(f"…另有 {len(alerts) - 5} 則，點擊開啟戰情室查看全部")

    payload = {
        "topic": topic,
        "title": f"{'🚨' if has_crit else '⚡'} {test_tag}Market Pulse 警報（{len(alerts)}則）",
        "message": "\n".join(lines),
        "priority": 4 if has_crit else 3,
        "tags": ["chart_with_upwards_trend", "rotating_light" if has_crit else "bell"],
        "click": DASHBOARD_URL,
        "actions": [
            {"action": "view", "label": "開啟戰情室", "url": DASHBOARD_URL, "clear": True}
        ],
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
    print(f"[ntfy] Push delivered (HTTP {status}, {len(alerts)} items).")
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description="Dispatch Market Pulse alerts via Gmail & ntfy")
    parser.add_argument("--test", action="store_true", help="Force send a test notification using current alerts")
    parser.add_argument("--dry-run", action="store_true", help="Print formatted alert payload without sending")
    args = parser.parse_args()

    if not PENDING_PATH.exists():
        print(f"[alerts] No pending alerts file at {PENDING_PATH}; nothing to send.")
        return

    pkg = json.loads(PENDING_PATH.read_text(encoding="utf-8"))
    alerts: list[dict[str, Any]] = pkg.get("alerts") or []
    updated_at = pkg.get("generatedAtTaipei") or "--"
    mkt_sig = pkg.get("marketSignal") or {}

    if args.test and not alerts:
        alerts = pkg.get("boardPreview") or [
            {
                "severity": "high",
                "categoryLabel": "系統測試",
                "title": "Market Pulse 主動通知通道連線測試成功",
                "detail": "日後大盤／個股評級轉換、進入強烈買賣、觸及關鍵價或重大新聞時，系統將自動推送通知給您。",
                "time": updated_at,
            }
        ]

    if not alerts:
        print("[alerts] No newly triggered alerts this run — quiet mode (no spam).")
        return

    if args.dry_run:
        print(build_plain_text(alerts, updated_at, mkt_sig, args.test))
        return

    sent_any = False
    try:
        sent_any |= send_gmail(alerts, updated_at, mkt_sig, args.test)
    except Exception as exc:
        print(f"[gmail] Error: {exc}", file=sys.stderr)

    try:
        sent_any |= send_ntfy(alerts, updated_at, mkt_sig, args.test)
    except Exception as exc:
        print(f"[ntfy] Error: {exc}", file=sys.stderr)

    if not sent_any:
        print("[alerts] Alerts detected but no external channel secrets are configured yet.")


if __name__ == "__main__":
    main()
