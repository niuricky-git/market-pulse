#!/usr/bin/env python3
"""
Unit tests for Market Pulse V3.2 signal engine, holiday circuit breaker,
RSS news parsing, rolling events, and atomic alert delivery.
Zero external dependencies (Python stdlib unittest only).
"""

from __future__ import annotations

import copy
import datetime as dt
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import fetch_market_data as fmd  # noqa: E402
import send_alerts as sa  # noqa: E402


def _make_base_data() -> dict:
    return {
        "fx": {"USD_TWD": 32.5, "USD_JPY": 155.0},
        "indices": [
            {
                "symbol": "^TWII",
                "price": 41100.0,
                "change": 500.0,
                "changePct": 1.23,
                "weekPct": 2.1,
                "ma5": 40500.0,
                "ma20": 40600.0,
                "ma60": 42000.0,
                "ma240": 39700.0,
                "rsi14": 52.0,
                "lastDate": "2026-12-01",
            },
            {
                "symbol": "^SOX",
                "price": 11500.0,
                "change": 120.0,
                "changePct": 1.05,
                "ma20": 11000.0,
                "ma60": 11200.0,
                "ma200": 10800.0,
                "lastDate": "2026-11-30",
            },
            {
                "symbol": "^IXIC",
                "price": 25500.0,
                "change": 200.0,
                "changePct": 0.8,
                "lastDate": "2026-11-30",
            },
            {
                "symbol": "^GSPC",
                "price": 7500.0,
                "change": 50.0,
                "changePct": 0.67,
                "ma20": 7400.0,
                "ma60": 7450.0,
                "ma200": 7350.0,
                "lastDate": "2026-11-30",
            },
            {
                "symbol": "^TNX",
                "price": 4.90,
                "change": 0.02,
                "changePct": 0.4,
                "ma120": 4.82,
                "lastDate": "2026-11-30",
            },
        ],
        "taiwan": {
            "date": "2026-12-01",
            "indexDate": "2026-12-01",
            "chipsDate": "2026-12-01",
            "futuresDate": "2026-12-01",
            "volumeBillion": 5000.0,
            "keyLevels": {
                "panicLow": 35442,
                "support": 36800,
                "annualMa": 39700,
                "resistance": 42000,
                "monthMa": 40600,
            },
            "chips": {
                "foreignSpotBillion": 150.0,
                "trustSpotBillion": 30.0,
                "dealerSpotBillion": 10.0,
                "totalInstBillion": 190.0,
                "foreignFuturesNet": -20000,
                "marginBalanceBillion": 4300.0,
                "marginChangeBillion": 5.0,
            },
        },
        "stocks": [
            {
                "symbol": "MUU",
                "displayCode": "MUU",
                "name": "美光 2 倍做多 ETF",
                "market": "美股槓桿",
                "currency": "USD",
                "price": 10.5,
                "changePct": 1.0,
                "ma20": 14.0,
                "rsi14": 38.0,
                "lastDate": "2026-11-30",
                "strategy": {
                    "baseSignal": "strong_sell",
                    "nextStep": "反彈出清",
                    "alertTriggers": {
                        "above": 11.8,
                        "aboveSignal": "strong_sell",
                        "below": 8.8,
                        "belowSignal": "strong_sell",
                    },
                    "newsKeywords": ["美光", "MUU"],
                },
            },
            {
                "symbol": "2454.TW",
                "displayCode": "2454",
                "name": "聯發科",
                "market": "台股",
                "currency": "TWD",
                "price": 3900.0,
                "changePct": 1.5,
                "ma20": 3750.0,
                "rsi14": 52.0,
                "lastDate": "2026-12-01",
                "strategy": {
                    "baseSignal": "hold_bull",
                    "nextStep": "核心續抱",
                    "alertTriggers": {
                        "above": 4050,
                        "aboveSignal": "buy",
                        "aboveMsg": "突破頸線，勿隨意調節",  # contains 調節 in negative sense!
                        "below": 3500,
                        "belowSignal": "buy",
                    },
                    "newsKeywords": ["聯發科", "2454"],
                },
            },
        ],
        "events": [],
        "news": [],
    }


class TestMarketPulseV32(unittest.TestCase):
    def test_yahoo_chart_uses_adjclose_and_exchange_date_prev_close(self) -> None:
        # Simulate ex-dividend adjustment where raw close jumped from 100 -> 95 but adjclose stayed smooth
        base_ts = int(dt.datetime(2026, 11, 20, 13, 30, tzinfo=fmd.TZ_TAIPEI).timestamp())
        ts_list = [base_ts + i * 86400 for i in range(6)]
        raw_closes = [100.0, 100.0, 100.0, 100.0, 100.0, 95.0]
        adj_closes = [95.0, 95.0, 95.0, 95.0, 95.0, 95.0]
        payload = {
            "chart": {
                "result": [
                    {
                        "meta": {
                            "gmtoffset": 28800,
                            "regularMarketPrice": 95.2,  # differs >0.05% from closes[-1] on same date!
                            "regularMarketTime": ts_list[-1],
                        },
                        "timestamp": ts_list,
                        "indicators": {
                            "quote": [{"close": raw_closes, "high": raw_closes, "low": raw_closes}],
                            "adjclose": [{"adjclose": adj_closes}],
                        },
                    }
                ]
            }
        }
        res = fmd.parse_yahoo_chart_payload(payload)
        self.assertIsNotNone(res)
        assert res is not None
        # Same date as last bar => prevClose MUST be closes[-2] (100.0), NOT closes[-1] (95.0)
        self.assertEqual(res["prevClose"], 100.0)
        self.assertAlmostEqual(res["price"], 95.2, places=2)
        # Technical MA5 uses adjclose (95.0..95.2), not unadjusted 100.0
        self.assertTrue(res["adjustedTechnicals"])
        self.assertAlmostEqual(res["ma5"], 95.04, places=2)

    def test_us_holiday_flag_is_not_always_false(self) -> None:
        tw_hols = {dt.date.fromisoformat(x) for x in fmd.TW_FALLBACK_HOLIDAYS[2026]}
        us_hols = fmd.us_market_holidays(2026)
        # Fri 2026-11-27 06:30 Taipei corresponds to US Thu 2026-11-26 (Thanksgiving!)
        now_tg = dt.datetime(2026, 11, 27, 6, 30, tzinfo=fmd.TZ_TAIPEI)
        d = _make_base_data()
        d["indices"][0]["lastDate"] = "2026-11-26"
        d["indices"][3]["lastDate"] = "2026-11-25"
        health = fmd.evaluate_data_health(
            data=d,
            yahoo_ok=30,
            yahoo_total=30,
            twse_ok=True,
            taifex_ok=True,
            now_tw=now_tg,
            tw_holidays=tw_hols,
            us_holidays=us_hols,
        )
        self.assertTrue(health["us"]["isTodayHoliday"])
        self.assertEqual(health["us"]["missedTradingDays"], 0)
        self.assertEqual(health["status"], "healthy")

    def test_weekly_confirm_covers_both_tw_friday_and_us_saturday(self) -> None:
        tw_hols = {dt.date.fromisoformat(x) for x in fmd.TW_FALLBACK_HOLIDAYS[2026]}
        us_hols = fmd.us_market_holidays(2026)
        fri_1525 = dt.datetime(2026, 12, 4, 15, 25, tzinfo=fmd.TZ_TAIPEI)
        sat_0630 = dt.datetime(2026, 12, 5, 6, 30, tzinfo=fmd.TZ_TAIPEI)
        tue_1525 = dt.datetime(2026, 12, 1, 15, 25, tzinfo=fmd.TZ_TAIPEI)
        self.assertTrue(fmd.is_tw_weekly_confirm_day(fri_1525, tw_hols))
        self.assertFalse(fmd.is_tw_weekly_confirm_day(sat_0630, tw_hols))
        self.assertTrue(fmd.is_us_weekly_confirm_window(sat_0630, us_hols))
        self.assertFalse(fmd.is_tw_weekly_confirm_day(tue_1525, tw_hols))
        self.assertFalse(fmd.is_us_weekly_confirm_window(tue_1525, us_hols))

    def test_explicit_stock_triggers_ignore_chinese_substrings(self) -> None:
        d = _make_base_data()
        # Push 2454 above 4050; even though aboveMsg contains "調節", explicit aboveSignal="buy" wins!
        d["stocks"][1]["price"] = 4100.0
        fmd.evaluate_stock_signals(d)
        self.assertEqual(d["stocks"][1]["strategy"]["signalKey"], "buy")

    def test_stale_chips_isolated_from_effective_score(self) -> None:
        d = _make_base_data()
        d["taiwan"]["indexDate"] = "2026-12-01"
        d["taiwan"]["chipsDate"] = "2026-11-30"
        d["taiwan"]["chips"]["foreignSpotBillion"] = -400.0
        d["taiwan"]["chips"]["foreignFuturesNet"] = -100000
        health = {"chipsStaleVsIndex": True}
        sig = fmd.build_daily_signals(d, prev_state={}, is_weekly_confirm=False, data_health=health)
        # tech=+1, us=+2, macro=0, chips=-2 (isolated -> 0) => effectiveScore=+3, rawScore=+1
        self.assertEqual(sig["market"]["rawScore"], 1)
        self.assertEqual(sig["market"]["effectiveScore"], 3)
        self.assertIn("自動隔離", sig["market"]["chipsWeightNote"])

    def test_midweek_does_not_pollute_confirmed_regime_or_hysteresis(self) -> None:
        d = _make_base_data()
        # Simulate mid-week drop below MA240 by >1%
        d["indices"][0]["price"] = 38500.0
        d["indices"][3]["price"] = 7000.0  # SPX below 200MA
        d["indices"][1]["price"] = 9000.0  # SOX below 200MA
        d["indices"][4]["price"] = 5.70    # TNX +88bps shock
        prev_state = {
            "lastConfirmedMarketSignal": "buy",
            "lastConfirmedUsMarketSignal": "buy",
            "lastTwAboveMa240": True,
            "lastStockSignals": {"MUU": "strong_sell", "2454.TW": "hold_bull"},
            "lastStockPrices": {"MUU": 10.5, "2454.TW": 3900.0},
            "sentKeys": [],
            "alertCooldowns": {},
        }
        d["dailySignals"] = fmd.build_daily_signals(d, prev_state=prev_state, is_weekly_confirm=False)
        self.assertEqual(d["dailySignals"]["market"]["twSignal"]["signalKey"], "strong_sell")
        self.assertEqual(d["dailySignals"]["market"]["confirmedTwSignal"]["signalKey"], "buy")

        now_wed = dt.datetime(2026, 12, 2, 15, 25, tzinfo=fmd.TZ_TAIPEI)
        _, new_push, next_state = fmd.detect_alerts(
            d, prev_state, [], now_wed, data_health={"signalsFrozen": False}, is_weekly_confirm=False
        )
        # Mid-week extreme emits warning push, but MUST NOT flip confirmed regime or hysteresis flag!
        self.assertEqual(next_state["lastConfirmedMarketSignal"], "buy")
        self.assertEqual(next_state["lastConfirmedUsMarketSignal"], "buy")
        self.assertTrue(next_state["lastTwAboveMa240"])
        self.assertTrue(any(a["dedupKey"] == "mkt_midweek_extreme:strong_sell" for a in new_push))

    def test_circuit_breaker_freezes_state_and_suppresses_trading_and_macro_alerts(self) -> None:
        d = _make_base_data()
        d["indices"][4]["change"] = 0.25  # huge 25bp TNX move that would normally fire macro_alert
        d["dailySignals"] = fmd.build_daily_signals(d, prev_state={}, is_weekly_confirm=True)
        prev_state = {
            "lastMarketSignal": "buy",
            "lastConfirmedMarketSignal": "buy",
            "lastUsMarketSignal": "buy",
            "lastConfirmedUsMarketSignal": "buy",
            "lastTwAboveMa240": True,
            "lastTwiiPrice": 41000.0,
            "lastStockSignals": {"MUU": "strong_sell", "2454.TW": "hold_bull"},
            "lastStockPrices": {"MUU": 10.5, "2454.TW": 3900.0},
            "sentKeys": [],
            "alertCooldowns": {},
        }
        now_t = dt.datetime(2026, 12, 2, 15, 25, tzinfo=fmd.TZ_TAIPEI)
        frozen_health = {"signalsFrozen": True, "status": "circuit_breaker", "issues": ["Yahoo 失敗"]}
        ui_alerts, new_push, next_state = fmd.detect_alerts(
            d, prev_state, [], now_t, data_health=frozen_health, is_weekly_confirm=True
        )
        cats = {a["category"] for a in ui_alerts}
        self.assertEqual(cats, {"data_health"})
        self.assertEqual(len(new_push), 1)
        self.assertEqual(new_push[0]["category"], "data_health")
        # Confirmed & raw market state must remain untouched
        self.assertEqual(next_state["lastMarketSignal"], "buy")
        self.assertEqual(next_state["lastConfirmedMarketSignal"], "buy")

    def test_cooldown_prevents_daily_spam_for_strong_sell_and_price_levels(self) -> None:
        d = _make_base_data()
        fmd.evaluate_stock_signals(d)
        d["dailySignals"] = fmd.build_daily_signals(d, prev_state={}, is_weekly_confirm=False)
        prev_state = {
            "lastConfirmedMarketSignal": "buy",
            "lastConfirmedUsMarketSignal": "strong_buy",
            "lastTwAboveMa240": True,
            "lastTwiiPrice": 42500.0,
            "lastStockSignals": {"MUU": "strong_sell", "2454.TW": "hold_bull"},
            "lastStockPrices": {"MUU": 10.4, "2454.TW": 3900.0},
            "sentKeys": [],
            # Already alerted 2 days ago (within 7-day cooldown)
            "alertCooldowns": {"extreme_sig:MUU:strong_sell": "2026-11-30"},
        }
        now_t = dt.datetime(2026, 12, 2, 15, 25, tzinfo=fmd.TZ_TAIPEI)
        _, new_push, _ = fmd.detect_alerts(
            d, prev_state, [], now_t, data_health={"signalsFrozen": False}, is_weekly_confirm=False
        )
        # MUU moved only +1% and is within 7-day cooldown -> MUST NOT spam!
        self.assertFalse(any(a.get("symbol") == "MUU" for a in new_push))

    def test_news_gmt_to_taipei_and_strict_catalyst_filter(self) -> None:
        # 05:41 GMT must become 13:41 Taipei!
        parsed = fmd.parse_rss_pubdate_taipei("Mon, 30 Nov 2026 05:41:00 GMT")
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed.strftime("%m/%d %H:%M"), "11/30 13:41")

        # News containing ONLY company name ("輝達" / "美光") without a real catalyst MUST NOT trigger!
        d = _make_base_data()
        fmd.evaluate_stock_signals(d)
        d["dailySignals"] = fmd.build_daily_signals(d, prev_state={}, is_weekly_confirm=False)
        prev_state = {
            "lastConfirmedMarketSignal": "buy",
            "lastConfirmedUsMarketSignal": "strong_buy",
            "lastStockSignals": {"MUU": "strong_sell", "2454.TW": "hold_bull"},
            "sentKeys": [],
            "alertCooldowns": {"extreme_sig:MUU:strong_sell": "2026-12-01"},
        }
        fluff_news = [
            {"title": "DDR6 為什麼要變短變快？從輝達與美光看記憶體架構演進", "source": "Blog", "published": "12/01 10:00", "tag": "個股", "link": "https://example.com/1"},
            {"title": "美光公布 Q1 財報大幅優於預期，調高 HBM 指引", "source": "Reuters", "published": "12/01 11:00", "tag": "個股", "link": "https://example.com/2"},
        ]
        now_t = dt.datetime(2026, 12, 1, 15, 25, tzinfo=fmd.TZ_TAIPEI)
        _, new_push, _ = fmd.detect_alerts(
            d, prev_state, fluff_news, now_t, data_health={"signalsFrozen": False}, is_weekly_confirm=False
        )
        news_alerts = [a for a in new_push if a["category"] == "breaking_news"]
        self.assertEqual(len(news_alerts), 1)
        self.assertIn("財報", news_alerts[0]["title"])

    def test_send_alerts_atomic_ack_only_on_delivery_success(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = pathlib.Path(tmp)
            state_file = tmp_p / "alert_state.json"
            pending_file = tmp_p / "pending.json"
            state_file.write_text(
                json.dumps({"schemaVersion": 3, "sentKeys": [], "alertCooldowns": {}}),
                encoding="utf-8",
            )
            pending_file.write_text(
                json.dumps(
                    {
                        "generatedAtTaipei": "2026/12/01 15:25 台北時間",
                        "todayIso": "2026-12-01",
                        "statePath": str(state_file),
                        "marketSignal": {"signalLabel": "分批買進", "suggestedEquityPct": "90%–100%"},
                        "alerts": [
                            {
                                "id": "2026-12-01:extreme_sig:MUU:strong_sell",
                                "dedupKey": "extreme_sig:MUU:strong_sell",
                                "cooldownDays": 7,
                                "severity": "high",
                                "categoryLabel": "強烈訊號警戒",
                                "title": "MUU 強烈建議賣出",
                                "detail": "test",
                                "time": "12/01 15:25",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            # 1) All configured channels fail -> rc=1 AND alert_state MUST NOT record cooldown!
            with mock.patch.object(sa, "send_gmail", return_value="skipped"), \
                 mock.patch.object(sa, "send_ntfy", side_effect=RuntimeError("network down")):
                rc = sa.dispatch(pending_file, is_test=False, dry_run=False)
                self.assertEqual(rc, 1)
                st_after_fail = json.loads(state_file.read_text(encoding="utf-8"))
                self.assertEqual(st_after_fail["alertCooldowns"], {})

            # 2) --test succeeds -> rc=0 AND alert_state MUST NOT be mutated!
            with mock.patch.object(sa, "send_gmail", return_value="skipped"), \
                 mock.patch.object(sa, "send_ntfy", return_value="sent"):
                rc = sa.dispatch(pending_file, is_test=True, dry_run=False)
                self.assertEqual(rc, 0)
                st_after_test = json.loads(state_file.read_text(encoding="utf-8"))
                self.assertEqual(st_after_test["alertCooldowns"], {})

            # 3) Normal run succeeds -> rc=0 AND cooldown IS atomically recorded!
            with mock.patch.object(sa, "send_gmail", return_value="skipped"), \
                 mock.patch.object(sa, "send_ntfy", return_value="sent"):
                rc = sa.dispatch(pending_file, is_test=False, dry_run=False)
                self.assertEqual(rc, 0)
                st_after_ok = json.loads(state_file.read_text(encoding="utf-8"))
                self.assertEqual(
                    st_after_ok["alertCooldowns"].get("extreme_sig:MUU:strong_sell"),
                    "2026-12-01",
                )

    def test_rolling_events_populates_future_dates(self) -> None:
        d = _make_base_data()
        now_t = dt.datetime(2026, 12, 20, 15, 25, tzinfo=fmd.TZ_TAIPEI)
        fmd.ensure_rolling_events(d, now_t)
        titles = [e["title"] for e in d["events"]]
        self.assertTrue(any("營收" in t for t in titles))
        self.assertTrue(any("台指期" in t for t in titles))

    def test_us_friday_sharp_move_does_not_realert_monday_taipei(self) -> None:
        d = _make_base_data()
        d["stocks"][0]["lastDate"] = "2026-11-27"  # US Friday
        d["stocks"][0]["changePct"] = 14.74        # Sharp move on US Friday
        fmd.evaluate_stock_signals(d)
        d["dailySignals"] = fmd.build_daily_signals(d, prev_state={}, is_weekly_confirm=False)
        prev_state = {
            "lastConfirmedMarketSignal": "buy",
            "lastConfirmedUsMarketSignal": "strong_buy",
            "lastStockSignals": {"MUU": "strong_sell", "2454.TW": "hold_bull"},
            # Already pushed Saturday morning TPE for US session 2026-11-27
            "sentKeys": ["sharp_extreme:MUU:2026-11-27"],
            "alertCooldowns": {},
        }
        mon_tpe = dt.datetime(2026, 11, 30, 15, 25, tzinfo=fmd.TZ_TAIPEI)
        _, new_push, _ = fmd.detect_alerts(
            d, prev_state, [], mon_tpe, data_health={"signalsFrozen": False}, is_weekly_confirm=False
        )
        self.assertFalse(any(a.get("symbol") == "MUU" for a in new_push))


class TestWeeklyReview(unittest.TestCase):
    def test_weekly_review_catches_rot_drift_missing_secret_and_plaintext_leak(self) -> None:
        import weekly_review as wr  # noqa: E402

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / "data").mkdir()
            d = _make_base_data()
            d["updatedAt"] = "2026-12-05T06:30:00+08:00"
            d["updatedAtTaipei"] = "2026/12/05 06:30 台北時間"
            d["dataHealth"] = {"status": "healthy", "issues": [], "staleStocks": [], "anomalyStocks": []}
            d["sourceStatus"] = {"yahoo": "ok (30/30)", "twse": "ok", "taifex": "ok", "news": "ok (8)"}
            # Inject stale commentary (>14d old date & drifted MA240) and drifted stock trigger (>+15%)
            d["taiwan"]["chips"]["techSummary"] = "自 11/10 反彈重返年線（約 38,000）附近"
            d["stocks"][0]["price"] = 15.0  # >15% above alertTriggers.above (11.8)
            d["dailySignals"] = fmd.build_daily_signals(d, prev_state={}, is_weekly_confirm=True)
            (root / "data" / "market_data.json").write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
            (root / "data" / "alert_state.json").write_text(
                json.dumps({"schemaVersion": 3, "alertCooldowns": {}}), encoding="utf-8"
            )
            (root / "data" / "vault.enc.json").write_text(
                json.dumps({"v": 1, "cipher": "AES-256-GCM", "iterations": 200000, "salt": "a", "iv": "b", "ct": "c"}),
                encoding="utf-8",
            )
            (root / "index.html").write_text("<html><body>6 位數 PIN & GSU</body></html>", encoding="utf-8")
            (root / "vault.plain.json").write_text("{}", encoding="utf-8")

            now_sat = dt.datetime(2026, 12, 5, 9, 0, tzinfo=fmd.TZ_TAIPEI)
            res = wr.run_audit(
                root=root,
                now_tw=now_sat,
                env={"GMAIL_USER": "test@example.com", "NTFY_TOPIC": "demo", "REPO_VISIBILITY": "PUBLIC"},
            )
            titles = [f["title"] for f in res["findings"]]
            self.assertGreaterEqual(res["snapshot"]["counts"]["P0"], 2)  # plaintext file + public PII
            self.assertTrue(any("GMAIL_APP_PASSWORD" in t for t in titles))
            self.assertTrue(any("未來 30 天內已無任何排定市場事件" in t for t in titles))
            self.assertTrue(any("人工靜態評論已過時" in t for t in titles))
            self.assertTrue(any("觸發價已顯著偏離" in t for t in titles))

            safe_md = wr.render_markdown_report(res, sanitized=True)
            full_md = wr.render_markdown_report(res, sanitized=False)
            self.assertNotIn("個股行動佇列覆核", safe_md)
            self.assertIn("個股行動佇列覆核", full_md)


if __name__ == "__main__":
    unittest.main()
