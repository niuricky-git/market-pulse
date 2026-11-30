(() => {
  'use strict';

  const LOCAL_VAULT_KEY = 'mp_vault_local_enc_v1';
  const PREF_THEME_KEY = 'mp_theme';
  const PREF_COLOR_KEY = 'mp_color_mode';
  const PBKDF2_ITERATIONS = 200000;

  const SIGNAL_ORDER = {
    strong_sell: 1,
    strong_buy: 2,
    sell: 3,
    trim_bounce: 4,
    buy: 5,
    tax_sell: 6,
    hold_bull: 7,
    hold_wait: 8,
  };

  const SPECTRUM_STEPS = [
    { key: 'strong_sell', short: '強烈賣', tone: 'strong-sell' },
    { key: 'sell', short: '賣出', tone: 'sell' },
    { key: 'trim_bounce', short: '逢彈減', tone: 'trim' },
    { key: 'hold_wait', short: '觀望', tone: 'wait' },
    { key: 'hold_bull', short: '續抱', tone: 'hold-bull' },
    { key: 'buy', short: '分批買', tone: 'buy' },
    { key: 'strong_buy', short: '強烈買', tone: 'strong-buy' },
  ];

  let market = null;
  let cloudVaultEnc = null;
  let vault = null;        // Decrypted object — lives in RAM only!
  let activePin = null;    // Lives in RAM only!
  let usingLocalOverride = false;

  const uiState = {
    view: 'brief',
    ratingFilter: 'all',
    marketFilter: 'all',
    sortBy: 'priority',
    includeGsu: false,
    eventMarketFilter: 'all',
    briefStockGroup: 'all',
  };

  /* -------------------- Utilities -------------------- */
  function escHtml(str) {
    return String(str ?? '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function safeCardId(symbol) {
    return 'stock-card-' + String(symbol || '').replace(/[^a-zA-Z0-9_-]/g, '_');
  }

  function fmtNum(n, digits = 2) {
    if (n === null || n === undefined || Number.isNaN(Number(n))) return '--';
    return Number(n).toLocaleString('en-US', {
      minimumFractionDigits: digits,
      maximumFractionDigits: digits,
    });
  }

  function fmtPrice(n, currency) {
    if (n === null || n === undefined || Number.isNaN(Number(n))) return '--';
    const val = Number(n);
    const digits = val < 5 ? 3 : val >= 1000 ? 0 : 2;
    const prefix = currency === 'USD' ? 'US$' : currency === 'HKD' ? 'HK$' : '';
    return prefix + fmtNum(val, digits);
  }

  function fmtLevel(n, currency) {
    if (n === null || n === undefined) return '--';
    if (typeof n === 'string') return n;
    return fmtPrice(n, currency);
  }

  function fmtWan(twd, digits = 1) {
    if (twd === null || twd === undefined || Number.isNaN(Number(twd))) return '--';
    return fmtNum(twd / 10000, digits) + ' 萬';
  }

  function fmtSignedWan(twd, digits = 1) {
    if (twd === null || twd === undefined || Number.isNaN(Number(twd))) return '--';
    const sign = twd > 0 ? '+' : '';
    return sign + fmtNum(twd / 10000, digits) + ' 萬';
  }

  function fmtSignedTwd(twd) {
    if (twd === null || twd === undefined || Number.isNaN(Number(twd))) return '--';
    const sign = twd > 0 ? '+' : '';
    if (Math.abs(twd) >= 100000) return sign + fmtNum(twd / 10000, 1) + '萬';
    return sign + 'NT$' + fmtNum(Math.round(twd), 0);
  }

  function fmtPct(p) {
    if (p === null || p === undefined || Number.isNaN(Number(p))) return '--';
    const val = Number(p);
    return (val > 0 ? '+' : '') + val.toFixed(2) + '%';
  }

  function dirClass(v) {
    if (v > 0) return 'up';
    if (v < 0) return 'down';
    return 'muted';
  }

  function getTaipeiTodayIso() {
    try {
      return new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Taipei' }).format(new Date());
    } catch (_) {
      return new Date().toISOString().slice(0, 10);
    }
  }

  function diffDaysIso(targetIso, baseIso) {
    const t = Date.parse(targetIso + 'T00:00:00Z');
    const b = Date.parse(baseIso + 'T00:00:00Z');
    if (Number.isNaN(t) || Number.isNaN(b)) return null;
    return Math.round((t - b) / 86400000);
  }

  function showToast(msg) {
    const el = document.getElementById('toast');
    el.textContent = msg;
    el.classList.remove('hidden');
    clearTimeout(showToast._timer);
    showToast._timer = setTimeout(() => el.classList.add('hidden'), 2800);
  }

  function buildConvictionMeter(level = 3, tone = 'wait') {
    const n = Math.max(1, Math.min(5, Math.round(Number(level) || 3)));
    let bars = '';
    for (let i = 1; i <= 5; i++) {
      bars += `<span class="conv-bar ${i <= n ? 'on ' + escHtml(tone) : ''}"></span>`;
    }
    return `<span class="conv-meter" title="建議強度 ${n}/5" aria-label="建議強度 ${n}/5">${bars}</span>`;
  }

  function signalBucketOf(signalKey) {
    if (signalKey === 'strong_sell' || signalKey === 'sell' || signalKey === 'trim_bounce') return 'sell_group';
    if (signalKey === 'tax_sell') return 'tax_group';
    if (signalKey === 'strong_buy' || signalKey === 'buy') return 'buy_group';
    if (signalKey === 'hold_bull') return 'hold_bull';
    return 'hold_wait';
  }

  function signalPrefixIcon(signalKey) {
    if (signalKey === 'strong_sell') return '🚨 ';
    if (signalKey === 'strong_buy') return '🔥 ';
    if (signalKey === 'tax_sell') return '🧾 ';
    return '';
  }

  /* -------------------- WebCrypto AES-256-GCM -------------------- */
  function bufToB64(uint8) {
    let bin = '';
    for (let i = 0; i < uint8.length; i++) bin += String.fromCharCode(uint8[i]);
    return btoa(bin);
  }

  function b64ToBuf(b64) {
    const bin = atob(b64);
    const out = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
    return out;
  }

  async function deriveAesKey(pin, saltBytes, iterations = PBKDF2_ITERATIONS) {
    const baseKey = await crypto.subtle.importKey(
      'raw',
      new TextEncoder().encode(pin),
      'PBKDF2',
      false,
      ['deriveKey']
    );
    return crypto.subtle.deriveKey(
      { name: 'PBKDF2', salt: saltBytes, iterations, hash: 'SHA-256' },
      baseKey,
      { name: 'AES-GCM', length: 256 },
      false,
      ['encrypt', 'decrypt']
    );
  }

  async function decryptVaultPayload(encObj, pin) {
    const salt = b64ToBuf(encObj.salt);
    const iv = b64ToBuf(encObj.iv);
    const ct = b64ToBuf(encObj.ct);
    const key = await deriveAesKey(pin, salt, encObj.iterations || PBKDF2_ITERATIONS);
    const plainBuf = await crypto.subtle.decrypt({ name: 'AES-GCM', iv }, key, ct);
    return JSON.parse(new TextDecoder().decode(plainBuf));
  }

  async function encryptVaultPayload(plainObj, pin) {
    const salt = crypto.getRandomValues(new Uint8Array(16));
    const iv = crypto.getRandomValues(new Uint8Array(12));
    const key = await deriveAesKey(pin, salt, PBKDF2_ITERATIONS);
    const encoded = new TextEncoder().encode(JSON.stringify(plainObj));
    const cipherBuf = await crypto.subtle.encrypt({ name: 'AES-GCM', iv }, key, encoded);
    return {
      v: 1,
      kdf: 'PBKDF2-SHA256',
      iterations: PBKDF2_ITERATIONS,
      cipher: 'AES-256-GCM',
      salt: bufToB64(salt),
      iv: bufToB64(iv),
      ct: bufToB64(new Uint8Array(cipherBuf)),
    };
  }

  /* -------------------- SVG Sparkline -------------------- */
  function buildSparkline(points, w = 88, h = 28) {
    if (!Array.isArray(points) || points.length < 2) return '';
    const nums = points.map(Number).filter((x) => !Number.isNaN(x));
    if (nums.length < 2) return '';
    const min = Math.min(...nums);
    const max = Math.max(...nums);
    const span = max - min || 1;
    const pad = 2.5;
    const coords = nums.map((v, i) => {
      const x = (i / (nums.length - 1)) * (w - pad * 2) + pad;
      const y = h - pad - ((v - min) / span) * (h - pad * 2);
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    });
    const trendUp = nums[nums.length - 1] >= nums[0];
    const stroke = trendUp ? 'var(--up)' : 'var(--down)';
    const lastPt = coords[coords.length - 1].split(',');
    return `
      <svg width="${w}" height="${h}" viewBox="0 0 ${w} ${h}" aria-hidden="true">
        <polyline fill="none" stroke="${stroke}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" points="${coords.join(' ')}" />
        <circle cx="${lastPt[0]}" cy="${lastPt[1]}" r="2.2" fill="${stroke}" />
      </svg>
    `;
  }

  /* -------------------- Signals & 7-Tier Classification -------------------- */
  function getDailySignals() {
    if (market?.dailySignals) return market.dailySignals;
    const twii = (market?.indices || []).find((i) => i.symbol === '^TWII') || {};
    const tnx = (market?.indices || []).find((i) => i.symbol === '^TNX') || {};
    const chips = market?.taiwan?.chips || {};
    return {
      market: {
        badge: '盤勢追蹤中',
        tone: 'watch',
        stance: chips.techSummary || '依最新收盤均線與籌碼動態評估操作節奏。',
        twLine: `加權收 ${fmtNum(twii.price, 0)}（日 ${fmtPct(twii.changePct)}）`,
        usLine: '請參考上方即時美股指數與費半強弱。',
        twSignal: { signalKey: 'hold_wait', signalLabel: '觀望不殺低', signalTone: 'wait', suggestedEquityPct: '75%–85%', conviction: 3 },
        usSignal: { signalKey: 'hold_bull', signalLabel: '偏多續抱', signalTone: 'hold-bull', suggestedEquityPct: '85%–95%' },
        dimensions: [],
        scenarios: [],
      },
      chips: {
        badge: '籌碼追蹤',
        tone: 'watch',
        summary: chips.futuresNote || chips.foreignStreakNote || '',
      },
      macro: {
        badge: tnx.price >= 4.5 ? '高利率環境' : '利率中性',
        tone: tnx.price >= 4.5 ? 'warning' : 'watch',
        summary: `美債 10Y 殖利率 ${fmtNum(tnx.price, 2)}%，關注後續央行利率決策與匯率變化。`,
      },
    };
  }

  function getStockSignalMeta(stk) {
    const strat = stk.strategy || {};
    const key = strat.signalKey || strat.baseSignal || (
      stk.rating === 'core' ? 'buy' : stk.rating === 'trim' ? 'sell' : 'hold_wait'
    );
    const labelMap = {
      strong_buy: '強烈買進',
      buy: '分批買進',
      hold_bull: '偏多續抱',
      hold_wait: '觀望不殺低',
      trim_bounce: '逢彈減碼',
      sell: '建議賣出',
      strong_sell: '強烈建議賣出',
      tax_sell: '留待抵稅賣出',
    };
    const toneMap = {
      strong_buy: 'strong-buy',
      buy: 'buy',
      hold_bull: 'hold-bull',
      hold_wait: 'wait',
      trim_bounce: 'trim',
      sell: 'sell',
      strong_sell: 'strong-sell',
      tax_sell: 'tax',
    };
    return {
      key,
      label: strat.signalLabel || labelMap[key] || '觀望不殺低',
      tone: strat.signalTone || toneMap[key] || 'wait',
      bucket: signalBucketOf(key),
      priority: SIGNAL_ORDER[key] ?? 9,
      conviction: strat.conviction || 3,
      shortReason: strat.shortReason || stk.chipsNote || '',
      nextStep: strat.nextStep || stk.publicNote || '',
      flipRule: strat.flipRule || '',
      levels: strat.levels || null,
    };
  }

  /* -------------------- Valuation Engine -------------------- */
  function getFxRate(currency) {
    const fx = market?.fx || { USD_TWD: 32.935, HKD_TWD: 4.21 };
    if (currency === 'USD') return fx.USD_TWD;
    if (currency === 'HKD') return fx.HKD_TWD;
    return 1;
  }

  function computePositionMetrics(stockObj, holdingObj) {
    if (!holdingObj) return null;
    const fx = getFxRate(holdingObj.currency || stockObj.currency);
    const price = Number(stockObj.price || 0);
    const change = Number(stockObj.change || 0);
    const shares = Number(holdingObj.shares || 0);
    const mvTwd = shares * price * fx;
    const todayPnlTwd = shares * change * fx;
    const hasCost = holdingObj.avgCost !== null && holdingObj.avgCost !== undefined && holdingObj.avgCost > 0;
    const costTwd = hasCost ? shares * Number(holdingObj.avgCost) * fx : null;
    const unrealizedTwd = hasCost ? mvTwd - costTwd : null;
    const unrealizedPct = hasCost && costTwd > 0 ? (unrealizedTwd / costTwd) * 100 : null;
    return { fx, shares, mvTwd, todayPnlTwd, costTwd, unrealizedTwd, unrealizedPct, hasCost };
  }

  function computePortfolioTotals() {
    if (!vault || !market) return null;
    const stockMap = new Map(market.stocks.map((s) => [s.symbol, s]));
    const usdTwd = getFxRate('USD');

    let trackedStocksTwd = 0;
    let todayPnlTwd = 0;
    let totalCostTwd = 0;
    let totalUnrealizedTwd = 0;

    for (const h of vault.holdings || []) {
      const stk = stockMap.get(h.symbol);
      if (!stk) continue;
      const m = computePositionMetrics(stk, h);
      trackedStocksTwd += m.mvTwd;
      todayPnlTwd += m.todayPnlTwd;
      if (m.hasCost) {
        totalCostTwd += m.costTwd;
        totalUnrealizedTwd += m.unrealizedTwd;
      }
    }

    const otherStocksTwd = (vault.otherStocksUsd?.usdValue || 0) * usdTwd;
    let gsuTwd = 0;
    if (uiState.includeGsu && vault.unvestedGsu) {
      const goog = stockMap.get(vault.unvestedGsu.symbol || 'GOOG');
      if (goog) gsuTwd = vault.unvestedGsu.shares * goog.price * usdTwd;
    }

    const stocksTotalTwd = trackedStocksTwd + otherStocksTwd + gsuTwd;
    const bondsTotalTwd = (vault.bonds || []).reduce((acc, b) => acc + b.mvUsd * usdTwd, 0);
    const annualBondIncomeTwd = (vault.bonds || []).reduce((acc, b) => acc + (b.annualCouponUsd || 0) * usdTwd, 0);
    const cashTotalTwd = (vault.cashAccounts || []).reduce((acc, c) => acc + c.amount * getFxRate(c.currency), 0);
    const reTotalTwd = (vault.realEstate || []).reduce((acc, r) => acc + r.valTwd, 0);
    const debtTotalTwd = (vault.debts || []).reduce((acc, d) => acc + d.valTwd, 0);
    const monthlyDebtPmt = (vault.debts || []).reduce((acc, d) => acc + (d.monthlyPmt || 0), 0);

    const finTotalTwd = stocksTotalTwd + bondsTotalTwd + cashTotalTwd;
    const assetsTotalTwd = finTotalTwd + reTotalTwd;
    const netWorthTwd = assetsTotalTwd - debtTotalTwd;
    const todayPct = trackedStocksTwd > 0 ? (todayPnlTwd / (trackedStocksTwd - todayPnlTwd)) * 100 : 0;
    const unrealizedPct = totalCostTwd > 0 ? (totalUnrealizedTwd / totalCostTwd) * 100 : 0;

    return {
      trackedStocksTwd,
      stocksTotalTwd,
      otherStocksTwd,
      gsuTwd,
      todayPnlTwd,
      todayPct,
      totalUnrealizedTwd,
      unrealizedPct,
      bondsTotalTwd,
      annualBondIncomeTwd,
      cashTotalTwd,
      reTotalTwd,
      debtTotalTwd,
      monthlyDebtPmt,
      finTotalTwd,
      assetsTotalTwd,
      netWorthTwd,
    };
  }

  /* -------------------- Renderers -------------------- */
  function renderHeader() {
    const health = market?.dataHealth;
    const statusDot =
      health?.status === 'circuit_breaker'
        ? ' · 🔴 資料熔斷'
        : health?.status === 'degraded'
          ? ' · 🟡 部分延遲'
          : health?.status === 'healthy'
            ? ' · 🟢 資料正常'
            : '';
    document.getElementById('last-updated').textContent =
      `最後更新：${market.updatedAtTaipei || market.updatedAt}${statusDot}`;

    const banner = document.getElementById('data-health-banner');
    if (banner) {
      if (health && (health.status === 'circuit_breaker' || health.status === 'degraded')) {
        const isCrit = health.status === 'circuit_breaker';
        const issues = (health.issues || []).map((x) => escHtml(x)).join('；');
        const twInfo = health.tw ? `台股最後日期 ${escHtml(health.tw.lastDate || '--')}（落後 ${health.tw.missedTradingDays} 交易日）` : '';
        const usInfo = health.us ? `美股最後日期 ${escHtml(health.us.lastDate || '--')}（落後 ${health.us.missedTradingDays} 交易日）` : '';
        banner.className = `health-banner ${isCrit ? 'critical' : 'degraded'}`;
        banner.innerHTML = `
          <div class="health-banner-title">${isCrit ? '🚨 資料異常熔斷：已自動暫停買賣評級推播' : '⚠️ 部分行情來源延遲（已保留上期快取，防止歸零誤判）'}</div>
          <div class="health-banner-body">${issues}${twInfo || usInfo ? ` ｜ ${twInfo}・${usInfo}（已依台／美假日校正）` : ''}</div>
        `;
      } else {
        banner.className = 'health-banner hidden';
        banner.innerHTML = '';
      }
    }

    const unlocked = Boolean(vault);
    const btn = document.getElementById('btn-vault-toggle');
    btn.classList.toggle('unlocked', unlocked);
    document.getElementById('vault-btn-icon').textContent = unlocked ? '🔓' : '🔒';
    document.getElementById('vault-btn-label').textContent = unlocked ? '已解鎖 · 上鎖' : '解鎖持股';
    document.getElementById('mnav-vault-ico').textContent = unlocked ? '🔓' : '🔒';

    const optMv = document.getElementById('opt-sort-mv');
    optMv.disabled = !unlocked;
    optMv.textContent = unlocked ? '持股現值高→低' : '市值高→低（需解鎖）';
    if (!unlocked && uiState.sortBy === 'mvDesc') {
      uiState.sortBy = 'priority';
      document.getElementById('sort-select').value = 'priority';
    }
  }

  function renderTickerStrip() {
    const track = document.getElementById('ticker-track');
    const cards = (market.indices || []).map((idx) => {
      const isRate = idx.symbol === '^TNX';
      const priceText = isRate ? `${fmtNum(idx.price, 2)}%` : fmtNum(idx.price, idx.price >= 1000 ? 0 : 2);
      const chgText = isRate
        ? `${idx.change >= 0 ? '+' : ''}${Math.round(idx.change * 100)}bp`
        : fmtPct(idx.changePct);
      const cls = isRate ? (idx.change > 0 ? 'down' : 'up') : dirClass(idx.changePct);
      return `
        <div class="ticker-card">
          <div class="ticker-head">
            <span>${escHtml(idx.short || idx.symbol)}</span>
            <span class="mono ${cls}">${chgText}</span>
          </div>
          <div class="ticker-price mono">${priceText}</div>
          <div class="ticker-foot">
            <span class="ticker-chg muted">${escHtml(idx.name.slice(0, 6))}</span>
            ${buildSparkline(idx.sparkline, 66, 22)}
          </div>
        </div>
      `;
    });
    track.innerHTML = cards.join('');
  }

  /* -------------------- VIEW 1: COMMAND BRIEF -------------------- */
  function renderBriefAlerts() {
    const alerts = market.alerts || [];
    const critCount = alerts.filter((a) => a.severity === 'critical').length;
    const tagEl = document.getElementById('alerts-count-tag');
    tagEl.textContent = alerts.length
      ? `${alerts.length} 則訊號${critCount ? `（${critCount} 則緊急）` : ''}`
      : '今日盤面平穩・無異常觸發';

    const listEl = document.getElementById('brief-alerts-list');
    if (!alerts.length) {
      listEl.innerHTML = `<p class="panel-note">目前追蹤標的與大盤尚未觸發評級轉換或關鍵價位警報；每日 15:25、21:15 與 06:30 會持續自動監控。</p>`;
      return;
    }

    const shown = alerts.slice(0, 8);
    listEl.innerHTML = shown
      .map((a, idx) => {
        const sev = a.severity || 'high';
        const icon = sev === 'critical' ? '🚨' : sev === 'high' ? '⚡' : '🗓️';
        const spanCls = shown.length % 2 === 1 && idx === shown.length - 1 ? ' featured-span' : '';
        const inner = `
          <div class="alert-item-head">
            <span class="alert-cat-badge ${escHtml(sev)}">${icon} ${escHtml(a.categoryLabel || '訊號')}</span>
            <span class="muted mono">${escHtml(a.time || '')}</span>
          </div>
          <div class="alert-title">${escHtml(a.title)}</div>
          <div class="alert-detail">${escHtml(a.detail)}</div>
        `;
        if (a.link && /^https?:\/\//i.test(a.link)) {
          return `<a class="alert-item clickable ${escHtml(sev)}${spanCls}" href="${escHtml(a.link)}" target="_blank" rel="noopener noreferrer">${inner}</a>`;
        }
        if (a.symbol) {
          return `<button type="button" class="alert-item clickable ${escHtml(sev)}${spanCls}" data-jump-symbol="${escHtml(a.symbol)}">${inner}</button>`;
        }
        return `<div class="alert-item ${escHtml(sev)}${spanCls}">${inner}</div>`;
      })
      .join('');
  }

  function renderBriefView() {
    const unlocked = Boolean(vault);
    const signals = getDailySignals();
    const mkt = signals.market || {};
    const twSig = mkt.twSignal || { signalKey: 'hold_wait', signalLabel: '觀望不殺低', signalTone: 'wait', suggestedEquityPct: '55%–65%', conviction: 3 };
    const confirmedTw = mkt.confirmedTwSignal || twSig;
    const usSig = mkt.usSignal || { signalKey: 'hold_bull', signalLabel: '偏多續抱', signalTone: 'hold-bull' };

    // 1. Unlocked compact portfolio pulse strip
    const pulseStrip = document.getElementById('brief-portfolio-strip');
    if (unlocked) {
      const t = computePortfolioTotals();
      pulseStrip.classList.remove('hidden');
      document.getElementById('brief-pulse-metrics').innerHTML = `
        <div class="pulse-kv">
          <span class="pulse-k">持股現值</span>
          <span class="pulse-v mono">${fmtWan(t.stocksTotalTwd, 1)}</span>
        </div>
        <div class="pulse-kv">
          <span class="pulse-k">今日損益</span>
          <span class="pulse-v mono ${dirClass(t.todayPnlTwd)}">${fmtSignedTwd(t.todayPnlTwd)} (${fmtPct(t.todayPct)})</span>
        </div>
        <div class="pulse-kv">
          <span class="pulse-k">未實現損益</span>
          <span class="pulse-v mono ${dirClass(t.totalUnrealizedTwd)}">${fmtSignedWan(t.totalUnrealizedTwd, 1)} (${fmtPct(t.unrealizedPct)})</span>
        </div>
        <div class="pulse-kv">
          <span class="pulse-k">即時淨資產</span>
          <span class="pulse-v mono">${fmtWan(t.netWorthTwd, 0)}</span>
        </div>
      `;
    } else {
      pulseStrip.classList.add('hidden');
    }

    // 2. Hero: Immediate Recommendations & Actions
    const actionTitle = document.getElementById('brief-action-title');
    const unlockBtn = document.getElementById('btn-brief-unlock');
    const mktBadge = document.getElementById('brief-market-badge');
    const stanceEl = document.getElementById('brief-stance-line');

    actionTitle.textContent = unlocked
      ? `給你的核心建議 ＆ 現在的操作（共 ${(vault.personalPlaybook || []).length} 項）`
      : '建議現在的操作（公開市場框架）';
    unlockBtn.classList.toggle('hidden', unlocked);

    mktBadge.textContent = mkt.frozen ? '資料熔斷・保留上期判讀' : (mkt.badge || twSig.signalLabel);
    mktBadge.className = `verdict-pill ${escHtml(mkt.frozen ? 'trim' : (mkt.tone || 'watch'))}`;
    stanceEl.textContent = `今日盤勢定調：${mkt.stance || ''}`;

    const actionsContainer = document.getElementById('brief-actions-list');
    if (unlocked) {
      const items = vault.personalPlaybook || [];
      const toneLabel = {
        danger: '立即優先',
        positive: '核心紀律',
        warning: '耐心觀察',
        accent: '稅務規劃',
      };
      actionsContainer.innerHTML = items
        .map((p, idx) => {
          const tone = p.tone || 'accent';
          const spanCls = items.length % 2 === 1 && idx === 0 ? ' featured-span' : '';
          return `
            <div class="action-priority-item ${escHtml(tone)}${spanCls}">
              <div class="action-priority-head">
                <span class="priority-badge ${escHtml(tone)} mono">P${idx + 1}・${toneLabel[tone] || '重點'}</span>
                <span class="action-priority-title">${escHtml(p.title)}</span>
              </div>
              <p class="action-priority-body">${escHtml(p.body)}</p>
            </div>
          `;
        })
        .join('');
    } else {
      const pubItems = market.publicActions || [];
      actionsContainer.innerHTML = pubItems
        .map((a, idx) => {
          const tone = a.tone || 'accent';
          const spanCls = pubItems.length % 2 === 1 && idx === 0 ? ' featured-span' : '';
          return `
            <div class="action-priority-item ${escHtml(tone)}${spanCls}">
              <div class="action-priority-head">
                <span class="priority-badge ${escHtml(tone)} mono">${escHtml(a.priority || `P${idx + 1}`)}・${escHtml(a.tag || '建議')}</span>
                <span class="action-priority-title">${escHtml(a.title)}</span>
              </div>
              <p class="action-priority-body">${escHtml(a.body)}</p>
            </div>
          `;
        })
        .join('');
    }

    // 3. Live Alert Radar
    renderBriefAlerts();

    // 4. Detailed Market Analysis (7-Tier Spectrum + 4-Dim + 3 Scenarios + TWII Level Bar)
    const twii = (market.indices || []).find((i) => i.symbol === '^TWII');
    const tw = market.taiwan || {};
    const lv = tw.keyLevels || { panicLow: 35442, annualMa: 39648, resistance: 40000, monthMa: 40861 };

    const mktPill = document.getElementById('brief-mkt-pill');
    const midweekDiff = confirmedTw.signalKey && confirmedTw.signalKey !== twSig.signalKey;
    mktPill.textContent = midweekDiff
      ? `台股確認：${confirmedTw.signalLabel}（盤中預覽：${twSig.signalLabel}）`
      : `台股：${twSig.signalLabel}`;
    mktPill.className = `sig-pill ${escHtml((midweekDiff ? confirmedTw.signalTone : twSig.signalTone) || 'wait')}`;
    document.getElementById('brief-eq-pct-tag').textContent = `建議水位 ${twSig.suggestedEquityPct || '--'}`;

    const usEqTxt = usSig.suggestedEquityPct ? ` (${escHtml(usSig.suggestedEquityPct)})` : '';
    const spectrumHtml = `
      <div class="spectrum-wrap">
        <div class="spectrum-top">
          <span><strong>台股 7 級溫度計</strong></span>
          <span>美股：<span class="sig-pill ${escHtml(usSig.signalTone || 'hold-bull')}">${escHtml(usSig.signalLabel)}${usEqTxt}</span></span>
        </div>
        <div class="spectrum-track">
          ${SPECTRUM_STEPS.map((st) => {
            const active = st.key === twSig.signalKey;
            return `<div class="spectrum-seg ${active ? 'active ' + st.tone : ''}">${st.short}</div>`;
          }).join('')}
        </div>
      </div>
    `;

    const disciplineHtml = mkt.disciplineNote
      ? `<div class="discipline-note"><strong>🧭 操作紀律：</strong>${escHtml(mkt.disciplineNote)}</div>`
      : '';

    const dims = mkt.dimensions || [];
    const dimHtml = dims.length
      ? `
        <div class="dim-grid">
          ${dims
            .map((dm) => {
              const sStr = dm.score > 0 ? `+${dm.score}` : String(dm.score);
              return `
                <div class="dim-tile">
                  <div class="dim-head">
                    <span>${escHtml(dm.name)}</span>
                    <span class="dim-score sig-pill ${escHtml(dm.tone || 'wait')} mono">${sStr}</span>
                  </div>
                  <div class="dim-status">${escHtml(dm.status)}</div>
                </div>
              `;
            })
            .join('')}
        </div>
      `
      : '';

    let levelBarHtml = '';
    if (twii) {
      const minV = Math.min(lv.panicLow, twii.price) * 0.995;
      const maxV = Math.max(lv.monthMa, lv.resistance, twii.price) * 1.005;
      const pct = Math.max(4, Math.min(96, ((twii.price - minV) / (maxV - minV || 1)) * 100));
      levelBarHtml = `
        <div class="mini-level-bar">
          <div class="mini-level-top">
            <span><strong>加權指數</strong> <span class="mono">${fmtNum(twii.price, 0)}</span></span>
            <span class="mono ${dirClass(twii.changePct)}" style="font-weight:700">${fmtPct(twii.changePct)} ・ 量 ${fmtNum(tw.volumeBillion, 0)} 億</span>
          </div>
          <div class="mini-level-track">
            <div class="mini-level-fill" style="width:${pct.toFixed(1)}%"></div>
            <div class="mini-level-dot" style="left:${pct.toFixed(1)}%"></div>
          </div>
          <div class="mini-level-labels mono">
            <span>前低 ${fmtNum(lv.panicLow, 0)}</span>
            <span>年線 ${fmtNum(lv.annualMa, 0)}</span>
            <span>壓力 ${fmtNum(lv.resistance, 0)}</span>
            <span>月線 ${fmtNum(lv.monthMa, 0)}</span>
          </div>
        </div>
      `;
    }

    const scenarios = mkt.scenarios || [];
    const scenariosHtml = scenarios.length
      ? `
        <div class="scenario-list">
          ${scenarios
            .map(
              (sc) => `
                <div class="scenario-item ${escHtml(sc.tone || 'wait')}">
                  <div class="scenario-head">
                    <span class="sig-pill ${escHtml(sc.tone || 'wait')}">${escHtml(sc.tag)}</span>
                    <span>${escHtml(sc.trigger)}</span>
                  </div>
                  <div class="scenario-action">→ ${escHtml(sc.action)}</div>
                </div>
              `
            )
            .join('')}
        </div>
      `
      : '';

    document.getElementById('brief-market-body').innerHTML = `
      ${spectrumHtml}
      ${disciplineHtml}
      ${dimHtml}
      ${levelBarHtml}
      ${scenariosHtml}
      <div class="analysis-points">
        <div><strong>台股現況：</strong>${escHtml(mkt.twLine || '')}</div>
        <div><strong>美股連動：</strong>${escHtml(mkt.usLine || '')}</div>
      </div>
    `;

    // 5. Chips Analysis
    const chips = tw.chips || {};
    const chipsPill = document.getElementById('brief-chips-pill');
    chipsPill.textContent = signals.chips.badge;
    chipsPill.className = `verdict-pill ${escHtml(signals.chips.tone || 'watch')}`;

    const fSpot = Number(chips.foreignSpotBillion || 0);
    const tSpot = Number(chips.trustSpotBillion || 0);
    const fFut = Number(chips.foreignFuturesNet || 0);
    const mBal = chips.marginBalanceBillion;
    const mChg = Number(chips.marginChangeBillion || 0);
    const chipsDt = tw.chipsDate || tw.date || '--';
    const futDt = tw.futuresDate ? ` (${escHtml(tw.futuresDate)})` : '';
    const marginDt = tw.marginDate ? ` (${escHtml(tw.marginDate)})` : '';

    document.getElementById('brief-chips-body').innerHTML = `
      <div class="kpi-quad">
        <div class="kpi-tile">
          <span class="kpi-tile-label">外資現貨 (${escHtml(chipsDt)})</span>
          <span class="kpi-tile-val mono ${dirClass(fSpot)}">${fSpot >= 0 ? '+' : ''}${fmtNum(fSpot, 1)} 億</span>
        </div>
        <div class="kpi-tile">
          <span class="kpi-tile-label">投信現貨</span>
          <span class="kpi-tile-val mono ${dirClass(tSpot)}">${tSpot >= 0 ? '+' : ''}${fmtNum(tSpot, 1)} 億</span>
        </div>
        <div class="kpi-tile">
          <span class="kpi-tile-label">外資台指期未平倉${futDt}</span>
          <span class="kpi-tile-val mono ${dirClass(fFut)}">${fFut >= 0 ? '+' : ''}${fmtNum(fFut, 0)} 口</span>
        </div>
        <div class="kpi-tile">
          <span class="kpi-tile-label">上市融資餘額${marginDt}</span>
          <span class="kpi-tile-val mono">${fmtNum(mBal, 0)} 億 <small class="muted">(${mChg >= 0 ? '+' : ''}${fmtNum(mChg, 1)})</small></span>
        </div>
      </div>
      <div class="analysis-points">
        <div><strong>籌碼結論：</strong>${escHtml(signals.chips.summary)}</div>
        <div><strong>期貨攻防：</strong>${escHtml(chips.futuresNote || '')}</div>
        <div><strong>內資動向：</strong>${escHtml(chips.domesticNote || '')}</div>
      </div>
    `;

    // 6. Upcoming US & Taiwan Key Events Radar
    renderBriefEvents();

    // 7. Macro Analysis
    const fx = market.fx || {};
    const tnx = (market.indices || []).find((i) => i.symbol === '^TNX');
    const macroPill = document.getElementById('brief-macro-pill');
    macroPill.textContent = signals.macro.badge;
    macroPill.className = `verdict-pill ${escHtml(signals.macro.tone || 'warning')}`;

    const tnxShock = signals.macro?.tnxShockBps;
    const tnxShockChip =
      tnxShock !== null && tnxShock !== undefined
        ? `<span class="macro-chip"><span class="muted">美債距半年線</span><strong class="mono">${tnxShock >= 0 ? '+' : ''}${tnxShock} bps</strong></span>`
        : '';

    document.getElementById('brief-macro-meters').innerHTML = `
      <span class="macro-chip">
        <span class="muted">美債 10Y</span>
        <strong class="mono">${tnx ? fmtNum(tnx.price, 2) + '%' : '--'}</strong>
      </span>
      ${tnxShockChip}
      <span class="macro-chip">
        <span class="muted">USD/TWD</span>
        <strong class="mono">${fmtNum(fx.USD_TWD, 2)}</strong>
      </span>
      <span class="macro-chip">
        <span class="muted">USD/JPY</span>
        <strong class="mono">${fmtNum(fx.USD_JPY, 1)}</strong>
      </span>
    `;
    document.getElementById('brief-macro-summary').textContent = signals.macro.summary;
    document.getElementById('brief-macro-cards').innerHTML = (market.macroBriefs || [])
      .map(
        (b) => `
          <div class="brief-card">
            <span class="brief-tag">${escHtml(b.tag)}</span>
            <div class="brief-title">${escHtml(b.title)}</div>
            <p class="brief-body">${escHtml(b.body)}</p>
          </div>
        `
      )
      .join('');

    // 8. Individual Stock 7-Tier Action Matrix
    renderBriefStockMatrix();
  }

  function renderBriefEvents() {
    const todayIso = getTaipeiTodayIso();
    const filter = uiState.eventMarketFilter;
    const allEvents = (market.events || []).map((ev) => {
      const diff = diffDaysIso(ev.date, todayIso);
      return { ...ev, diff };
    });

    const filtered = allEvents.filter((ev) => {
      if (filter === 'all') return true;
      if (filter === 'US') return ev.market === 'US' || String(ev.marketLabel || '').includes('美');
      if (filter === 'TW') return ev.market === 'TW' || String(ev.marketLabel || '').includes('台');
      if (filter === 'GLOBAL') return ev.market === 'GLOBAL' || String(ev.title || '').includes('央行') || String(ev.title || '').includes('FOMC');
      return true;
    });

    const upcomingCount = allEvents.filter((e) => e.diff === null || e.diff >= 0).length;
    document.getElementById('events-upcoming-tag').textContent = `近期 ${upcomingCount} 件關鍵大事`;

    const container = document.getElementById('brief-events-list');
    if (!filtered.length) {
      container.innerHTML = `<p class="panel-note">此分類目前無排定事件。</p>`;
      return;
    }

    filtered.sort((a, b) => {
      const aPast = a.diff !== null && a.diff < 0 ? 1 : 0;
      const bPast = b.diff !== null && b.diff < 0 ? 1 : 0;
      if (aPast !== bPast) return aPast - bPast;
      return String(a.date).localeCompare(String(b.date));
    });

    container.innerHTML = filtered
      .map((ev, idx) => {
        const isPast = ev.diff !== null && ev.diff < 0;
        const spanCls = filtered.length % 2 === 1 && idx === filtered.length - 1 ? ' featured-span' : '';
        let cdText = ev.dateLabel || ev.date;
        let cdCls = '';
        if (ev.diff !== null) {
          if (ev.diff < 0) {
            cdText = '已過';
          } else if (ev.diff === 0) {
            cdText = '今天';
            cdCls = 'soon';
          } else if (ev.diff === 1) {
            cdText = '明天';
            cdCls = 'soon';
          } else if (ev.diff <= 5) {
            cdText = `D-${ev.diff}`;
            cdCls = 'soon';
          } else {
            cdText = `D-${ev.diff}`;
            cdCls = 'upcoming';
          }
        }
        const mktCls = ev.market === 'US' ? 'us' : ev.market === 'TW' ? 'tw' : 'global';
        const impLabel = ev.impact === 'high' ? '高影響' : '中影響';
        return `
          <div class="event-card ${isPast ? 'past' : ''}${spanCls}">
            <div class="event-countdown ${cdCls}">
              <span class="ev-days mono">${escHtml(cdText)}</span>
              <span class="ev-date-short mono">${escHtml((ev.dateLabel || ev.date).slice(0, 11))}</span>
            </div>
            <div class="event-main">
              <div class="event-meta-row">
                <span class="ev-mkt-tag ${mktCls}">${escHtml(ev.marketLabel || ev.market)}</span>
                <span class="ev-impact ${escHtml(ev.impact || 'medium')}">${impLabel}</span>
                <span class="muted">${escHtml(ev.timeTaipei || '')}</span>
              </div>
              <div class="event-title">${escHtml(ev.title)}</div>
              <p class="event-summary">${escHtml(ev.summary)}</p>
            </div>
          </div>
        `;
      })
      .join('');
  }

  function renderBriefStockMatrix() {
    const unlocked = Boolean(vault);
    const holdingMap = new Map((vault?.holdings || []).map((h) => [h.symbol, h]));

    document.getElementById('brief-stocks-title').textContent = unlocked
      ? '給你的個股精細操作建議（7 級燈號・點擊看明細）'
      : '建議個股操作速覽（7 級精細燈號）';
    document.getElementById('brief-stocks-mode-tag').textContent = unlocked
      ? '已解鎖・個人專屬操作指令'
      : '公開觀察・解鎖看個人指令';

    const items = (market.stocks || []).map((stk) => {
      const h = holdingMap.get(stk.symbol) || null;
      const metrics = h ? computePositionMetrics(stk, h) : null;
      const sig = getStockSignalMeta(stk);
      return { stk, h, metrics, sig };
    });

    const groups = {
      sell_group: items.filter((x) => x.sig.bucket === 'sell_group'),
      tax_group: items.filter((x) => x.sig.bucket === 'tax_group'),
      buy_group: items.filter((x) => x.sig.bucket === 'buy_group'),
      hold_bull: items.filter((x) => x.sig.bucket === 'hold_bull'),
      hold_wait: items.filter((x) => x.sig.bucket === 'hold_wait'),
    };

    Object.values(groups).forEach((arr) => {
      arr.sort((a, b) => {
        if (a.sig.priority !== b.sig.priority) return a.sig.priority - b.sig.priority;
        return (b.metrics?.mvTwd || 0) - (a.metrics?.mvTwd || 0);
      });
    });

    document.getElementById('cnt-grp-sell').textContent = groups.sell_group.length;
    document.getElementById('cnt-grp-tax').textContent = groups.tax_group.length;
    document.getElementById('cnt-grp-buy').textContent = groups.buy_group.length;
    document.getElementById('cnt-grp-bull').textContent = groups.hold_bull.length;
    document.getElementById('cnt-grp-wait').textContent = groups.hold_wait.length;

    const groupDefs = [
      {
        key: 'sell_group',
        title: '強烈建議賣出 / 建議賣出 / 逢彈減碼',
        sub: '最優先降槓桿止血、反彈汰弱換核心',
      },
      {
        key: 'buy_group',
        title: '強烈買進 / 分批買進（長期核心累積）',
        sub: '紀律定期加碼或逢回撿便宜',
      },
      {
        key: 'hold_bull',
        title: '偏多續抱（抱牢核心等目標區）',
        sub: '基本面強勁、低檔切忌亂賣',
      },
      {
        key: 'hold_wait',
        title: '觀望不殺低（錯殺修復 / 收息防禦）',
        sub: '等待止跌反彈訊號再評估調整',
      },
      {
        key: 'tax_group',
        title: '留待抵稅賣出（配對節稅專用）',
        sub: '切勿單獨亂賣，留待配對海外獲利同步清算',
      },
    ];

    const selected = uiState.briefStockGroup;
    const activeDefs = selected === 'all' ? groupDefs : groupDefs.filter((g) => g.key === selected);

    document.getElementById('brief-stocks-list').innerHTML = activeDefs
      .map((def) => {
        const list = groups[def.key];
        if (!list.length) return '';
        const rowsHtml = list
          .map(({ stk, h, metrics, sig }) => {
            const advice = unlocked && h ? h.personalAction : sig.nextStep;
            const mvBit = unlocked && metrics
              ? `<span class="mono muted">${fmtWan(metrics.mvTwd, 1)}</span>`
              : '';
            const lv = sig.levels;
            const levelsBit = lv
              ? `<div class="action-row-levels mono">
                  <span>${escHtml(lv.supportLabel || '防守')} <strong>${escHtml(fmtLevel(lv.support, stk.currency))}</strong></span>
                  <span>${escHtml(lv.actionLabel || '操作帶')} <strong>${escHtml(lv.actionZone)}</strong></span>
                  <span>${escHtml(lv.targetLabel || '目標')} <strong>${escHtml(fmtLevel(lv.target, stk.currency))}</strong></span>
                </div>`
              : '';
            return `
              <button type="button" class="action-row ${escHtml(sig.tone)}" data-jump-symbol="${escHtml(stk.symbol)}">
                <div class="action-row-top">
                  <div class="action-row-id">
                    <span class="stock-code mono">${escHtml(stk.displayCode)}</span>
                    <span class="stock-name">${escHtml(stk.name)}</span>
                    <span class="sig-pill ${escHtml(sig.tone)}">${signalPrefixIcon(sig.key)}${escHtml(sig.label)}</span>
                    ${buildConvictionMeter(sig.conviction, sig.tone)}
                  </div>
                  <div class="action-row-right">
                    ${mvBit}
                    <span class="mono"><strong>${fmtPrice(stk.price, stk.currency)}</strong></span>
                    <span class="mono ${dirClass(stk.changePct)}" style="font-weight:700">${fmtPct(stk.changePct)}</span>
                  </div>
                </div>
                ${levelsBit}
                <div class="action-row-advice"><strong>動作：</strong>${escHtml(advice)}</div>
              </button>
            `;
          })
          .join('');

        return `
          <div class="matrix-group">
            <div class="matrix-group-head ${def.key}">
              <span>${def.title}（${list.length}）</span>
              <span class="muted" style="font-weight:500">${def.sub}</span>
            </div>
            <div class="matrix-rows">${rowsHtml}</div>
          </div>
        `;
      })
      .join('');
  }

  /* -------------------- VIEW 2: HOLDINGS / INDIVIDUAL STOCKS -------------------- */
  function renderPortfolioHud() {
    const banner = document.getElementById('public-banner');
    const hud = document.getElementById('portfolio-hud');
    if (!vault) {
      banner.classList.remove('hidden');
      hud.classList.add('hidden');
      return;
    }
    banner.classList.add('hidden');
    hud.classList.remove('hidden');

    const t = computePortfolioTotals();
    document.getElementById('hud-stock-mv').textContent = fmtWan(t.stocksTotalTwd, 1);

    const todayEl = document.getElementById('hud-today-pnl');
    todayEl.textContent = `今日 ${fmtSignedTwd(t.todayPnlTwd)} (${fmtPct(t.todayPct)})`;
    todayEl.className = `hud-badge mono ${dirClass(t.todayPnlTwd)}`;

    const unrEl = document.getElementById('hud-unrealized');
    unrEl.textContent = `${fmtSignedWan(t.totalUnrealizedTwd, 1)} (${fmtPct(t.unrealizedPct)})`;
    unrEl.className = `mono ${dirClass(t.totalUnrealizedTwd)}`;

    document.getElementById('hud-fin-total').textContent = fmtWan(t.finTotalTwd, 0);
    document.getElementById('hud-net-worth').textContent = fmtWan(t.netWorthTwd, 0);
    document.getElementById('hud-bond-income').textContent = `約 ${fmtWan(t.annualBondIncomeTwd, 1)}/年`;

    const segs = [
      { label: '股票', val: t.stocksTotalTwd, color: '#d4a14c' },
      { label: '美元債', val: t.bondsTotalTwd, color: '#4d88cf' },
      { label: '現金定存', val: t.cashTotalTwd, color: '#2ea87e' },
      { label: '不動產', val: t.reTotalTwd, color: '#7d8fa3' },
    ];
    const total = segs.reduce((a, s) => a + s.val, 0) || 1;
    document.getElementById('hud-alloc-bar').innerHTML = segs
      .map((s) => `<div class="alloc-seg" style="width:${(s.val / total) * 100}%;background:${s.color}"></div>`)
      .join('');
    document.getElementById('hud-alloc-legend').innerHTML = segs
      .map(
        (s) => `
          <span class="legend-item">
            <span class="legend-dot" style="background:${s.color}"></span>
            <span>${s.label} <strong class="mono">${((s.val / total) * 100).toFixed(1)}%</strong> (${fmtWan(s.val, 0)})</span>
          </span>
        `
      )
      .join('');
  }

  function renderHoldingsGrid() {
    const unlocked = Boolean(vault);
    const holdingMap = new Map((vault?.holdings || []).map((h) => [h.symbol, h]));
    let list = (market.stocks || []).map((stk) => {
      const h = holdingMap.get(stk.symbol) || null;
      const metrics = h ? computePositionMetrics(stk, h) : null;
      const sig = getStockSignalMeta(stk);
      return { stk, h, metrics, sig };
    });

    // 7-Tier Bucket Filter
    if (uiState.ratingFilter !== 'all') {
      list = list.filter((x) => x.sig.bucket === uiState.ratingFilter);
    }

    // Market Filter
    if (uiState.marketFilter !== 'all') {
      list = list.filter((x) => {
        if (uiState.marketFilter === 'TW') return x.stk.currency === 'TWD';
        if (uiState.marketFilter === 'US') return x.stk.currency === 'USD';
        if (uiState.marketFilter === 'HK') return x.stk.currency === 'HKD';
        return true;
      });
    }

    // Sorting
    if (uiState.sortBy === 'priority') {
      list.sort((a, b) => a.sig.priority - b.sig.priority || (b.metrics?.mvTwd || 0) - (a.metrics?.mvTwd || 0));
    } else if (uiState.sortBy === 'dayDesc') {
      list.sort((a, b) => (b.stk.changePct || 0) - (a.stk.changePct || 0));
    } else if (uiState.sortBy === 'dayAsc') {
      list.sort((a, b) => (a.stk.changePct || 0) - (b.stk.changePct || 0));
    } else if (uiState.sortBy === 'momAsc') {
      list.sort((a, b) => (a.stk.momPct || 0) - (b.stk.momPct || 0));
    } else if (uiState.sortBy === 'mvDesc' && vault) {
      list.sort((a, b) => (b.metrics?.mvTwd || 0) - (a.metrics?.mvTwd || 0));
    }

    const grid = document.getElementById('stocks-grid');
    if (!list.length) {
      grid.innerHTML = `<div class="panel"><p class="panel-note">沒有符合篩選條件的標的。</p></div>`;
      return;
    }

    grid.innerHTML = list
      .map(({ stk, h, metrics, sig }) => {
        const dayCls = dirClass(stk.changePct);
        const momCls = dirClass(stk.momPct);
        const rsiText = stk.rsi14 !== null && stk.rsi14 !== undefined ? fmtNum(stk.rsi14, 1) : '--';
        const ma20Gap = stk.ma20 ? ((stk.price - stk.ma20) / stk.ma20) * 100 : null;

        let privateHtml = '';
        if (unlocked && h && metrics) {
          const shareLabel =
            stk.currency === 'TWD'
              ? `${fmtNum(h.shares / 1000, h.shares % 1000 === 0 ? 0 : 3)} 張`
              : `${fmtNum(h.shares, h.shares % 1 === 0 ? 0 : 2)} 股`;
          const lentBadge = h.lentShares > 0
            ? `<span class="lent-chip">出借 ${fmtNum(h.lentShares / 1000, h.lentShares % 1000 === 0 ? 0 : 1)}張</span>`
            : '';
          const costStr = metrics.hasCost
            ? fmtPrice(h.avgCost, stk.currency)
            : h.avgCost === 0 ? '配股零成本' : '已歸屬核心部位';
          const pnlStr = metrics.hasCost
            ? `${fmtSignedWan(metrics.unrealizedTwd, 1)} (${fmtPct(metrics.unrealizedPct)})`
            : `今日 ${fmtSignedTwd(metrics.todayPnlTwd)}`;
          const pnlCls = metrics.hasCost ? dirClass(metrics.unrealizedTwd) : dirClass(metrics.todayPnlTwd);

          privateHtml = `
            <div class="private-box">
              <div class="priv-kv">
                <span class="priv-k">個人持股</span>
                <span class="priv-v mono">${shareLabel}${lentBadge}</span>
              </div>
              <div class="priv-kv">
                <span class="priv-k">即時市值（台幣）</span>
                <span class="priv-v mono">${fmtWan(metrics.mvTwd, 1)}</span>
              </div>
              <div class="priv-kv">
                <span class="priv-k">加權均價</span>
                <span class="priv-v mono">${costStr}</span>
              </div>
              <div class="priv-kv">
                <span class="priv-k">${metrics.hasCost ? '未實現損益' : '今日損益'}</span>
                <span class="priv-v mono ${pnlCls}">${pnlStr}</span>
              </div>
            </div>
          `;
        }

        const actionTitle = unlocked && h
          ? `🎯 個人操作指令・${sig.label}`
          : `📌 建議操作・${sig.label}`;
        const actionText = unlocked && h ? h.personalAction : sig.nextStep;
        const lv = sig.levels;
        const levelsHtml = lv
          ? `
            <div class="levels-strip">
              <div class="level-cell">
                <span class="level-k">${escHtml(lv.supportLabel || '防守價')}</span>
                <span class="level-v mono">${escHtml(fmtLevel(lv.support, stk.currency))}</span>
              </div>
              <div class="level-cell">
                <span class="level-k">${escHtml(lv.actionLabel || '操作區間')}</span>
                <span class="level-v mono">${escHtml(lv.actionZone)}</span>
              </div>
              <div class="level-cell">
                <span class="level-k">${escHtml(lv.targetLabel || '目標/觸發')}</span>
                <span class="level-v mono">${escHtml(fmtLevel(lv.target, stk.currency))}</span>
              </div>
            </div>
          `
          : '';

        const flipHtml = sig.flipRule
          ? `<div class="flip-rule"><strong>警報轉換條件：</strong>${escHtml(sig.flipRule)}</div>`
          : '';

        return `
          <article class="stock-card" id="${safeCardId(stk.symbol)}">
            <div class="stock-top">
              <div class="stock-id-row">
                <span class="stock-code mono">${escHtml(stk.displayCode)}</span>
                <span class="stock-name">${escHtml(stk.name)}</span>
                <span class="mkt-tag">${escHtml(stk.market)}</span>
              </div>
              <div style="display:flex;align-items:center;gap:6px">
                <span class="sig-pill ${escHtml(sig.tone)}">${signalPrefixIcon(sig.key)}${escHtml(sig.label)}</span>
                ${buildConvictionMeter(sig.conviction, sig.tone)}
              </div>
            </div>

            <div class="stock-price-row">
              <div class="stock-price-main">
                <div class="price-now mono">${fmtPrice(stk.price, stk.currency)}</div>
                <div class="price-deltas mono">
                  <span class="${dayCls}">日 ${fmtPct(stk.changePct)}</span>
                  <span class="${momCls}">月 ${fmtPct(stk.momPct)}</span>
                </div>
              </div>
              ${buildSparkline(stk.sparkline, 96, 32)}
            </div>

            ${privateHtml}

            <div class="action-strip ${escHtml(sig.tone)}">
              <div class="action-strip-title">${escHtml(actionTitle)}</div>
              <div style="margin-bottom:4px"><strong>核心理由：</strong>${escHtml(sig.shortReason)}</div>
              <div><strong>現在動作：</strong>${escHtml(actionText)}</div>
              ${levelsHtml}
              ${flipHtml}
            </div>

            <div class="tech-mini-row">
              <div class="tech-mini-cell">
                <span>20MA</span>
                <strong class="mono">${stk.ma20 ? fmtNum(stk.ma20, stk.price < 5 ? 2 : 1) : '--'}</strong>
              </div>
              <div class="tech-mini-cell">
                <span>乖離</span>
                <strong class="mono ${ma20Gap !== null ? dirClass(ma20Gap) : ''}">${ma20Gap !== null ? fmtPct(ma20Gap) : '--'}</strong>
              </div>
              <div class="tech-mini-cell">
                <span>RSI(14)</span>
                <strong class="mono">${rsiText}</strong>
              </div>
            </div>

            <div class="stock-notes">
              <div><strong>技術位階：</strong>${escHtml(stk.techNote)}</div>
              <div><strong>籌碼基本面：</strong>${escHtml(stk.chipsNote)}</div>
            </div>
          </article>
        `;
      })
      .join('');
  }

  /* -------------------- VIEW 3: MARKET DEEP DIVE -------------------- */
  function renderMarketView() {
    const twii = (market.indices || []).find((i) => i.symbol === '^TWII');
    const tw = market.taiwan || {};
    const chips = tw.chips || {};
    document.getElementById('tw-date-badge').textContent = tw.date || '--';

    if (twii) {
      document.getElementById('tw-hero').innerHTML = `
        <div>
          <span class="tw-hero-price mono">${fmtNum(twii.price, 2)}</span>
          <span class="mono ${dirClass(twii.changePct)}" style="margin-left:8px;font-weight:700">
            ${twii.change >= 0 ? '+' : ''}${fmtNum(twii.change, 2)} (${fmtPct(twii.changePct)})
          </span>
        </div>
        <div class="muted mono" style="font-size:12px">成交量 ${fmtNum(tw.volumeBillion, 0)} 億</div>
      `;

      const lv = tw.keyLevels || { panicLow: 35442, support: 36800, annualMa: 39250, resistance: 40000, monthMa: 41500 };
      const minV = Math.min(lv.panicLow, twii.price) * 0.99;
      const maxV = Math.max(lv.monthMa, twii.price) * 1.01;
      const toX = (v) => 24 + ((v - minV) / (maxV - minV || 1)) * 372;
      const curX = toX(twii.price);
      const annX = toX(lv.annualMa);
      const resX = toX(lv.resistance);

      document.getElementById('tw-gauge').innerHTML = `
        <svg viewBox="0 0 420 84" style="width:100%;height:auto;display:block" role="img" aria-label="台灣加權指數關鍵位階">
          <rect x="24" y="34" width="372" height="10" rx="5" fill="var(--surface-2)" stroke="var(--border)" />
          <rect x="24" y="34" width="${Math.max(8, curX - 24).toFixed(1)}" height="10" rx="5" fill="var(--accent)" opacity="0.45" />
          <line x1="24" y1="24" x2="24" y2="54" stroke="var(--down)" stroke-width="2" />
          <text x="24" y="17" font-size="11" fill="var(--text-muted)" font-family="var(--font-mono)">${fmtNum(lv.panicLow, 0)}</text>
          <text x="24" y="70" font-size="11" fill="var(--text-muted)">前低支撐</text>

          <line x1="${annX.toFixed(1)}" y1="26" x2="${annX.toFixed(1)}" y2="52" stroke="var(--text-muted)" stroke-width="1.5" stroke-dasharray="3,2" />
          <text x="${annX.toFixed(1)}" y="70" font-size="11" fill="var(--text-muted)" text-anchor="middle">年線 ${fmtNum(lv.annualMa, 0)}</text>

          <line x1="${resX.toFixed(1)}" y1="24" x2="${resX.toFixed(1)}" y2="54" stroke="var(--up)" stroke-width="2" />
          <text x="${resX.toFixed(1)}" y="17" font-size="11" fill="var(--up)" text-anchor="middle" font-family="var(--font-mono)">${fmtNum(lv.resistance, 0)}</text>

          <circle cx="${curX.toFixed(1)}" cy="39" r="6.5" fill="var(--accent)" />
          <text x="${curX.toFixed(1)}" y="17" font-size="11" font-weight="700" fill="var(--accent)" text-anchor="middle" font-family="var(--font-mono)">現 ${fmtNum(twii.price, 0)}</text>
          <text x="396" y="70" font-size="11" fill="var(--text-muted)" text-anchor="end">月線 ${fmtNum(lv.monthMa, 0)}</text>
        </svg>
      `;

      const mas = [
        { k: '5日均線 (週線)', v: twii.ma5 },
        { k: '20日均線 (月線)', v: twii.ma20 },
        { k: '60日均線 (季線)', v: twii.ma60 },
        { k: '240日均線 (年線)', v: twii.ma240 },
      ];
      document.getElementById('tw-ma-grid').innerHTML = mas
        .map((m) => {
          const gap = m.v ? ((twii.price - m.v) / m.v) * 100 : null;
          return `
            <div class="ma-card">
              <span class="muted">${m.k}</span>
              <span class="mono">
                <strong>${m.v ? fmtNum(m.v, 0) : '--'}</strong>
                <span class="${gap !== null ? dirClass(gap) : ''}" style="margin-left:4px;font-size:11px">${gap !== null ? fmtPct(gap) : ''}</span>
              </span>
            </div>
          `;
        })
        .join('');
    }

    document.getElementById('tw-tech-summary').textContent = chips.techSummary || '';

    const foreignVal = Number(chips.foreignSpotBillion || 0);
    const trustVal = Number(chips.trustSpotBillion || 0);
    const dealerVal = Number(chips.dealerSpotBillion || 0);
    const futNet = Number(chips.foreignFuturesNet || 0);
    const marginBal = chips.marginBalanceBillion;
    const marginChg = chips.marginChangeBillion;

    document.getElementById('tw-inst-tag').textContent =
      `合計 ${chips.totalInstBillion >= 0 ? '+' : ''}${fmtNum(chips.totalInstBillion, 1)} 億`;

    const chipItems = [
      {
        title: '外資現貨買賣超',
        val: `${foreignVal >= 0 ? '+' : ''}${fmtNum(foreignVal, 2)} 億`,
        cls: dirClass(foreignVal),
        barPct: Math.min(100, Math.abs(foreignVal) / 4.5),
        barColor: foreignVal >= 0 ? 'var(--up)' : 'var(--down)',
        desc: chips.foreignStreakNote || '',
      },
      {
        title: '外資台指期未平倉淨口數',
        val: `${futNet >= 0 ? '+' : ''}${fmtNum(futNet, 0)} 口`,
        cls: dirClass(futNet),
        barPct: Math.min(100, Math.abs(futNet) / 1100),
        barColor: futNet >= 0 ? 'var(--up)' : 'var(--down)',
        desc: chips.futuresNote || '',
      },
      {
        title: '投信＋自營商現貨',
        val: `投信 ${trustVal >= 0 ? '+' : ''}${fmtNum(trustVal, 1)} 億 / 自營 ${dealerVal >= 0 ? '+' : ''}${fmtNum(dealerVal, 1)} 億`,
        cls: dirClass(trustVal),
        barPct: Math.min(100, Math.abs(trustVal) / 1.5),
        barColor: 'var(--core)',
        desc: chips.domesticNote || '',
      },
      {
        title: '上市融資餘額',
        val: `${fmtNum(marginBal, 1)} 億 (${marginChg >= 0 ? '+' : ''}${fmtNum(marginChg, 1)} 億)`,
        cls: 'muted',
        barPct: 68,
        barColor: 'var(--accent)',
        desc: '追蹤散戶籌碼清洗與搶短槓桿水位，大跌後宜觀察融資是否有效降溫。',
      },
    ];

    document.getElementById('tw-chips-list').innerHTML = chipItems
      .map(
        (c) => `
          <div class="chip-card">
            <div class="chip-head">
              <span>${c.title}</span>
              <span class="mono ${c.cls}">${c.val}</span>
            </div>
            <div class="chip-bar">
              <div class="chip-fill" style="width:${Math.max(6, c.barPct).toFixed(0)}%;background:${c.barColor}"></div>
            </div>
            <p class="chip-desc">${escHtml(c.desc)}</p>
          </div>
        `
      )
      .join('');

    const fx = market.fx || {};
    document.getElementById('fx-rate-tag').textContent = `USD/TWD ${fmtNum(fx.USD_TWD, 3)}`;

    const rows = (market.indices || []).map((idx) => {
      const isRate = idx.symbol === '^TNX';
      const priceStr = isRate ? `${fmtNum(idx.price, 2)}%` : fmtNum(idx.price, 2);
      const dayStr = isRate ? `${idx.change >= 0 ? '+' : ''}${Math.round(idx.change * 100)} bps` : fmtPct(idx.changePct);
      const cls = isRate ? (idx.change > 0 ? 'down' : 'up') : dirClass(idx.changePct);
      return `
        <tr>
          <td><strong>${escHtml(idx.name)}</strong> <span class="muted mono">${escHtml(idx.short)}</span></td>
          <td class="num mono"><strong>${priceStr}</strong></td>
          <td class="num mono ${cls}">${dayStr}</td>
          <td class="num mono ${dirClass(idx.weekPct)}">${fmtPct(idx.weekPct)}</td>
          <td class="num mono">${idx.rsi14 !== null ? fmtNum(idx.rsi14, 1) : '--'}</td>
        </tr>
      `;
    });

    rows.push(`
      <tr>
        <td><strong>美元 / 新台幣</strong> <span class="muted mono">USD/TWD</span></td>
        <td class="num mono"><strong>${fmtNum(fx.USD_TWD, 3)}</strong></td>
        <td class="num mono ${dirClass(fx.USD_TWD_pct)}">${fmtPct(fx.USD_TWD_pct)}</td>
        <td class="num mono muted">--</td>
        <td class="num mono muted">--</td>
      </tr>
      <tr>
        <td><strong>港幣 / 新台幣</strong> <span class="muted mono">HKD/TWD</span></td>
        <td class="num mono"><strong>${fmtNum(fx.HKD_TWD, 3)}</strong></td>
        <td class="num mono ${dirClass(fx.HKD_TWD_pct)}">${fmtPct(fx.HKD_TWD_pct)}</td>
        <td class="num mono muted">--</td>
        <td class="num mono muted">--</td>
      </tr>
      <tr>
        <td><strong>美元 / 日圓</strong> <span class="muted mono">USD/JPY</span></td>
        <td class="num mono"><strong>${fmtNum(fx.USD_JPY, 2)}</strong></td>
        <td class="num mono muted">--</td>
        <td class="num mono muted">--</td>
        <td class="num mono muted">--</td>
      </tr>
    `);
    document.getElementById('global-table-body').innerHTML = rows.join('');

    document.getElementById('macro-briefs').innerHTML = (market.macroBriefs || [])
      .map(
        (b) => `
          <div class="brief-card">
            <span class="brief-tag">${escHtml(b.tag)}</span>
            <div class="brief-title">${escHtml(b.title)}</div>
            <p class="brief-body">${escHtml(b.body)}</p>
          </div>
        `
      )
      .join('');

    const newsTag = document.getElementById('news-source-tag');
    newsTag.textContent = market.sourceStatus?.news?.startsWith('ok') ? '即時新聞同步' : '基準精選新聞';

    document.getElementById('news-list').innerHTML = (market.news || [])
      .map(
        (n) => `
          <a class="news-item" href="${escHtml(n.link)}" target="_blank" rel="noopener noreferrer">
            <div>
              <div class="news-title">${escHtml(n.title)}</div>
              <div class="news-meta">${escHtml(n.source)} ・ ${escHtml(n.published)}</div>
            </div>
            <span class="tag">${escHtml(n.tag || '財經')}</span>
          </a>
        `
      )
      .join('');
  }

  /* -------------------- VIEW 4: VAULT -------------------- */
  function renderVaultView() {
    const lockedPanel = document.getElementById('vault-locked-panel');
    const unlockedPanel = document.getElementById('vault-unlocked-panel');

    if (!vault) {
      lockedPanel.classList.remove('hidden');
      unlockedPanel.classList.add('hidden');
      return;
    }

    lockedPanel.classList.add('hidden');
    unlockedPanel.classList.remove('hidden');

    document.getElementById('vault-sync-status').textContent = usingLocalOverride
      ? '本機已加密暫存最新異動（建議匯出或貼回 AI 同步雲端）'
      : `已解密雲端加密帳本（最後建檔：${vault.updatedAt || '--'}）`;
    document.getElementById('btn-reset-local').classList.toggle('hidden', !usingLocalOverride);

    const pbItems = vault.personalPlaybook || [];
    const pbTitleEl = document.getElementById('vault-playbook-title');
    if (pbTitleEl) pbTitleEl.textContent = `個人持倉 ${pbItems.length} 大實戰操作紀律`;

    document.getElementById('personal-playbook').innerHTML = pbItems
      .map(
        (p) => `
          <div class="playbook-card ${escHtml(p.tone || '')}">
            <h3>${escHtml(p.title)}</h3>
            <p>${escHtml(p.body)}</p>
          </div>
        `
      )
      .join('');

    const symSel = document.getElementById('tr-symbol');
    if (!symSel.options.length) {
      const stockMap = new Map(market.stocks.map((s) => [s.symbol, s]));
      symSel.innerHTML = (vault.holdings || [])
        .map((h) => {
          const stk = stockMap.get(h.symbol);
          return `<option value="${escHtml(h.symbol)}">${escHtml(stk ? `${stk.displayCode} ${stk.name}` : h.symbol)}</option>`;
        })
        .join('');
    }
    const dateInput = document.getElementById('tr-date');
    if (!dateInput.value) dateInput.value = getTaipeiTodayIso();

    const usdTwd = getFxRate('USD');
    const totals = computePortfolioTotals();
    document.getElementById('bonds-total-tag').textContent = `合計 ${fmtWan(totals.bondsTotalTwd, 1)}`;
    document.getElementById('vault-bonds-list').innerHTML = (vault.bonds || [])
      .map(
        (b) => `
          <div class="ledger-row">
            <div>
              <div class="ledger-name">${escHtml(b.name)}</div>
              <div class="ledger-sub">面額 US$${fmtNum(b.faceUsd, 0)}｜年息 US$${fmtNum(b.annualCouponUsd, 0)}｜${escHtml(b.note)}</div>
            </div>
            <div class="ledger-val mono">
              <div>${fmtWan(b.mvUsd * usdTwd, 1)}</div>
              <div class="ledger-sub">US$${fmtNum(b.mvUsd, 0)}</div>
            </div>
          </div>
        `
      )
      .join('');

    document.getElementById('debt-pmt-tag').textContent = `月付 ${fmtNum(totals.monthlyDebtPmt, 0)} 元`;
    const balRows = [
      {
        name: `現金與定存總池（共 ${(vault.cashAccounts || []).length} 個帳戶）`,
        sub: (vault.cashAccounts || []).map((c) => c.name).join('・'),
        val: fmtWan(totals.cashTotalTwd, 1),
        cls: '',
      },
      ...(vault.realEstate || []).map((r) => ({
        name: r.name,
        sub: r.note || '不動產項目',
        val: fmtWan(r.valTwd, 0),
        cls: '',
      })),
      ...(vault.debts || []).map((d) => ({
        name: d.name,
        sub: `分類：${d.tag}｜月付 ${fmtNum(d.monthlyPmt, 0)} 元`,
        val: '-' + fmtWan(d.valTwd, 1),
        cls: 'down',
      })),
    ];

    document.getElementById('vault-balance-list').innerHTML = balRows
      .map(
        (r) => `
          <div class="ledger-row">
            <div>
              <div class="ledger-name">${escHtml(r.name)}</div>
              <div class="ledger-sub">${escHtml(r.sub)}</div>
            </div>
            <div class="ledger-val mono ${r.cls}">${r.val}</div>
          </div>
        `
      )
      .join('');

    const journal = [...(vault.tradeJournal || [])].reverse();
    document.getElementById('journal-count-tag').textContent = `${journal.length} 筆`;
    document.getElementById('trade-journal-body').innerHTML = journal
      .map(
        (j) => `
          <tr>
            <td class="mono">${escHtml(j.date)}</td>
            <td class="mono"><strong>${escHtml(j.symbol)}</strong></td>
            <td>${escHtml(j.action)}</td>
            <td class="num mono">${j.shares ? fmtNum(j.shares, 0) : '--'}</td>
            <td class="num mono">${j.price ? fmtPrice(j.price, j.currency) : '--'}</td>
            <td>${escHtml(j.note || '')}</td>
          </tr>
        `
      )
      .join('');
  }

  function renderAll() {
    if (!market) return;
    renderHeader();
    renderTickerStrip();
    renderBriefView();
    renderPortfolioHud();
    renderHoldingsGrid();
    renderMarketView();
    renderVaultView();
  }

  /* -------------------- View Switching & Jump Navigation -------------------- */
  function switchView(viewId, skipScroll = false) {
    uiState.view = viewId;
    document.querySelectorAll('.view').forEach((v) => v.classList.toggle('active', v.id === 'view-' + viewId));
    document.querySelectorAll('.nav-tab, .mnav-btn').forEach((b) => {
      b.classList.toggle('active', b.dataset.view === viewId);
    });
    if (!skipScroll) window.scrollTo({ top: 0, behavior: 'smooth' });
  }

  function jumpToStockCard(symbol) {
    uiState.ratingFilter = 'all';
    uiState.marketFilter = 'all';
    document.querySelectorAll('#rating-filters .pill').forEach((p) => {
      p.classList.toggle('active', p.dataset.rating === 'all');
    });
    document.getElementById('market-filter').value = 'all';
    renderHoldingsGrid();
    switchView('holdings', true);

    requestAnimationFrame(() => {
      const card = document.getElementById(safeCardId(symbol));
      if (!card) return;
      card.scrollIntoView({ behavior: 'smooth', block: 'center' });
      card.classList.remove('highlight-pulse');
      void card.offsetWidth;
      card.classList.add('highlight-pulse');
    });
  }

  function applyPreferences() {
    const savedTheme = localStorage.getItem(PREF_THEME_KEY) || 'dark';
    const savedColor = localStorage.getItem(PREF_COLOR_KEY) || 'tw';
    document.documentElement.dataset.theme = savedTheme;
    document.documentElement.dataset.colorMode = savedColor;
    document.getElementById('btn-theme').textContent = savedTheme === 'dark' ? '☀' : '☾';
    document.getElementById('btn-color-mode').textContent = savedColor === 'tw' ? '紅漲' : '綠漲';
  }

  /* -------------------- Vault Modal & Operations -------------------- */
  function openPinModal() {
    document.getElementById('pin-error').classList.add('hidden');
    document.getElementById('pin-input').value = '';
    document.getElementById('pin-modal').classList.remove('hidden');
    setTimeout(() => document.getElementById('pin-input').focus(), 40);
  }

  function closePinModal() {
    document.getElementById('pin-modal').classList.add('hidden');
  }

  function lockVault() {
    vault = null;
    activePin = null;
    usingLocalOverride = false;
    document.getElementById('tr-symbol').innerHTML = '';
    renderAll();
    showToast('已清除解密記憶並切換回公開模式');
  }

  async function tryUnlock(pin) {
    const errEl = document.getElementById('pin-error');
    const submitBtn = document.getElementById('btn-pin-submit');
    errEl.classList.add('hidden');
    submitBtn.disabled = true;
    submitBtn.textContent = '驗證解密中...';

    try {
      const localRaw = localStorage.getItem(LOCAL_VAULT_KEY);
      if (localRaw) {
        try {
          const localEnc = JSON.parse(localRaw);
          vault = await decryptVaultPayload(localEnc, pin);
          activePin = pin;
          usingLocalOverride = true;
          closePinModal();
          renderAll();
          showToast('已解鎖本機最新加密帳本與專屬建議');
          return;
        } catch (_) {
          // Fall through to cloud vault
        }
      }

      if (!cloudVaultEnc) {
        if (window.__INLINE_VAULT_ENC__) {
          cloudVaultEnc = window.__INLINE_VAULT_ENC__;
        } else {
          const resp = await fetch('data/vault.enc.json?t=' + Date.now(), { cache: 'no-store' });
          if (!resp.ok) throw new Error('無法載入加密檔');
          cloudVaultEnc = await resp.json();
        }
      }

      vault = await decryptVaultPayload(cloudVaultEnc, pin);
      activePin = pin;
      usingLocalOverride = false;
      closePinModal();
      renderAll();
      showToast('已解鎖專屬操作建議與個人持股戰情室');
    } catch (_) {
      errEl.classList.remove('hidden');
    } finally {
      submitBtn.disabled = false;
      submitBtn.textContent = '解鎖檢視';
    }
  }

  async function persistLocalVault() {
    if (!vault || !activePin) return;
    vault.updatedAt = getTaipeiTodayIso();
    const enc = await encryptVaultPayload(vault, activePin);
    localStorage.setItem(LOCAL_VAULT_KEY, JSON.stringify(enc));
    usingLocalOverride = true;
  }

  function downloadJsonFile(obj, filename) {
    const blob = new Blob([JSON.stringify(obj, null, 2) + '\n'], { type: 'application/json' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  async function handleTradeSubmit(e) {
    e.preventDefault();
    if (!vault || !activePin) return;

    const symbol = document.getElementById('tr-symbol').value;
    const action = document.getElementById('tr-action').value;
    const qty = Number(document.getElementById('tr-shares').value);
    const price = Number(document.getElementById('tr-price').value);
    const date = document.getElementById('tr-date').value;
    const noteRaw = document.getElementById('tr-note').value.trim();

    if (!(qty >= 0) || !(price >= 0)) return;

    const h = vault.holdings.find((x) => x.symbol === symbol);
    if (!h) return;

    let autoNote = noteRaw;
    if (action === '買進') {
      const oldShares = Number(h.shares || 0);
      const oldCost = h.avgCost !== null && h.avgCost !== undefined ? Number(h.avgCost) : price;
      const newShares = oldShares + qty;
      if (newShares > 0) {
        h.avgCost = Number(((oldShares * oldCost + qty * price) / newShares).toFixed(4));
      }
      h.shares = newShares;
    } else if (action === '賣出') {
      const oldShares = Number(h.shares || 0);
      const sellQty = Math.min(oldShares, qty);
      h.shares = Math.max(0, oldShares - sellQty);
      if (h.avgCost !== null && h.avgCost !== undefined && h.avgCost > 0) {
        const realized = sellQty * (price - h.avgCost);
        const rStr = `已實現損益 ${realized >= 0 ? '+' : ''}${fmtNum(realized, 0)} ${h.currency}`;
        autoNote = autoNote ? `${autoNote}｜${rStr}` : rStr;
      }
    } else if (action === '出借') {
      h.lentShares = Math.min(h.shares, (h.lentShares || 0) + qty);
    } else if (action === '還券') {
      h.lentShares = Math.max(0, (h.lentShares || 0) - qty);
    }

    vault.tradeJournal = vault.tradeJournal || [];
    vault.tradeJournal.push({
      date,
      symbol,
      action,
      shares: qty,
      price,
      currency: h.currency,
      note: autoNote || `${action}異動`,
    });

    await persistLocalVault();
    document.getElementById('tr-shares').value = '';
    document.getElementById('tr-price').value = '';
    document.getElementById('tr-note').value = '';
    renderAll();
    showToast(`已記錄 ${symbol} ${action} 並重新加密儲存`);
  }

  /* -------------------- Event Binding -------------------- */
  function bindEvents() {
    document.querySelectorAll('.nav-tab, .mnav-btn').forEach((btn) => {
      btn.addEventListener('click', () => switchView(btn.dataset.view));
    });

    document.querySelectorAll('[data-jump]').forEach((btn) => {
      btn.addEventListener('click', () => switchView(btn.dataset.jump));
    });

    document.getElementById('btn-theme').addEventListener('click', () => {
      const next = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
      localStorage.setItem(PREF_THEME_KEY, next);
      applyPreferences();
    });

    document.getElementById('btn-color-mode').addEventListener('click', () => {
      const next = document.documentElement.dataset.colorMode === 'tw' ? 'us' : 'tw';
      localStorage.setItem(PREF_COLOR_KEY, next);
      applyPreferences();
      showToast(next === 'tw' ? '已切換為台股習慣：紅漲綠跌' : '已切換為美股習慣：綠漲紅跌');
    });

    document.getElementById('btn-vault-toggle').addEventListener('click', () => {
      if (vault) lockVault();
      else openPinModal();
    });
    document.getElementById('btn-brief-unlock').addEventListener('click', openPinModal);
    document.getElementById('btn-banner-unlock').addEventListener('click', openPinModal);
    document.getElementById('btn-vault-panel-unlock').addEventListener('click', openPinModal);
    document.getElementById('btn-close-modal').addEventListener('click', closePinModal);
    document.getElementById('pin-modal').addEventListener('click', (e) => {
      if (e.target.id === 'pin-modal') closePinModal();
    });

    document.getElementById('pin-form').addEventListener('submit', (e) => {
      e.preventDefault();
      const pin = document.getElementById('pin-input').value.trim();
      if (pin) tryUnlock(pin);
    });

    // Alert radar jump-to-stock
    document.getElementById('brief-alerts-list').addEventListener('click', (e) => {
      const row = e.target.closest('[data-jump-symbol]');
      if (!row) return;
      jumpToStockCard(row.dataset.jumpSymbol);
    });

    // Brief view filters
    document.getElementById('event-filters').addEventListener('click', (e) => {
      const btn = e.target.closest('.pill');
      if (!btn) return;
      uiState.eventMarketFilter = btn.dataset.eventMarket;
      document.querySelectorAll('#event-filters .pill').forEach((p) => p.classList.toggle('active', p === btn));
      renderBriefEvents();
    });

    document.getElementById('brief-stock-filters').addEventListener('click', (e) => {
      const btn = e.target.closest('.pill');
      if (!btn) return;
      uiState.briefStockGroup = btn.dataset.actionGroup;
      document.querySelectorAll('#brief-stock-filters .pill').forEach((p) => p.classList.toggle('active', p === btn));
      renderBriefStockMatrix();
    });

    document.getElementById('brief-stocks-list').addEventListener('click', (e) => {
      const row = e.target.closest('[data-jump-symbol]');
      if (!row) return;
      jumpToStockCard(row.dataset.jumpSymbol);
    });

    // Holdings view filters
    document.getElementById('chk-include-gsu').addEventListener('change', (e) => {
      uiState.includeGsu = e.target.checked;
      renderPortfolioHud();
      renderBriefView();
    });

    document.getElementById('rating-filters').addEventListener('click', (e) => {
      const btn = e.target.closest('.pill');
      if (!btn) return;
      uiState.ratingFilter = btn.dataset.rating;
      document.querySelectorAll('#rating-filters .pill').forEach((p) => p.classList.toggle('active', p === btn));
      renderHoldingsGrid();
    });

    document.getElementById('market-filter').addEventListener('change', (e) => {
      uiState.marketFilter = e.target.value;
      renderHoldingsGrid();
    });

    document.getElementById('sort-select').addEventListener('change', (e) => {
      uiState.sortBy = e.target.value;
      renderHoldingsGrid();
    });

    // Vault operations
    document.getElementById('trade-form').addEventListener('submit', handleTradeSubmit);

    document.getElementById('btn-copy-trades').addEventListener('click', async () => {
      if (!vault) return;
      const recent = (vault.tradeJournal || []).slice(-5);
      const lines = [
        '【股市戰情室部位異動同步】',
        ...recent.map((r) => `- ${r.date}｜${r.symbol}｜${r.action} ${r.shares} 股 @ ${r.price} ${r.currency}（${r.note || ''}）`),
      ];
      try {
        await navigator.clipboard.writeText(lines.join('\n'));
        showToast('已複製最新異動紀錄，可直接貼回 AI 對話同步');
      } catch (_) {
        showToast('剪貼簿權限受限，請直接匯出加密檔');
      }
    });

    document.getElementById('btn-export-vault').addEventListener('click', async () => {
      if (!vault || !activePin) return;
      const enc = await encryptVaultPayload(vault, activePin);
      downloadJsonFile(enc, 'vault.enc.json');
      showToast('已下載最新 AES-256 加密檔 vault.enc.json');
    });

    document.getElementById('btn-change-pin').addEventListener('click', async () => {
      if (!vault) return;
      const nextPin = prompt('請輸入新的個人 PIN 碼（建議 6 位數字以上）：');
      if (!nextPin || nextPin.trim().length < 4) {
        if (nextPin !== null) showToast('PIN 碼長度至少需 4 碼');
        return;
      }
      const confirmPin = prompt('請再次輸入新 PIN 碼以確認：');
      if (confirmPin !== nextPin) {
        showToast('兩次輸入不一致，已取消更改');
        return;
      }
      activePin = nextPin.trim();
      const enc = await encryptVaultPayload(vault, activePin);
      localStorage.setItem(LOCAL_VAULT_KEY, JSON.stringify(enc));
      usingLocalOverride = true;
      downloadJsonFile(enc, 'vault.enc.json');
      renderVaultView();
      showToast('已更換 PIN 並下載新 vault.enc.json，上傳覆蓋 GitHub 即生效');
    });

    document.getElementById('btn-reset-local').addEventListener('click', async () => {
      if (!confirm('確定清除本機暫存異動並還原為 GitHub 雲端加密版本？')) return;
      localStorage.removeItem(LOCAL_VAULT_KEY);
      if (cloudVaultEnc && activePin) {
        try {
          vault = await decryptVaultPayload(cloudVaultEnc, activePin);
          usingLocalOverride = false;
          renderAll();
          showToast('已還原為雲端加密版本');
          return;
        } catch (_) {}
      }
      lockVault();
    });
  }

  /* -------------------- Init -------------------- */
  async function init() {
    applyPreferences();
    bindEvents();
    try {
      if (window.__INLINE_MARKET_DATA__) {
        market = window.__INLINE_MARKET_DATA__;
      } else {
        const resp = await fetch('data/market_data.json?t=' + Date.now(), { cache: 'no-store' });
        if (!resp.ok) throw new Error('HTTP ' + resp.status);
        market = await resp.json();
      }
      renderAll();
    } catch (err) {
      document.getElementById('last-updated').textContent = '行情資料載入失敗，請重新整理';
      console.error(err);
    }
  }

  init();
})();
