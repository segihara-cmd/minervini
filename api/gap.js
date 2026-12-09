// Vercel serverless — 목표주가 괴리율 Top N.
//
// 목표가는 CI(generate_gap.py)가 만든 스냅샷(api/data/gap.json)을 쓰고,
// 현재가만 네이버에서 실시간으로 갱신한다. Investing.com은 클라우드 IP를
// 403으로 막기 때문에 함수 안에서 재수집하지 않는다(예전 40~60초 타임아웃 원인).

const fs = require('fs');
const path = require('path');

const CORS = {
  'Access-Control-Allow-Origin': '*',
  'Access-Control-Allow-Methods': 'GET, OPTIONS',
  'Access-Control-Allow-Headers': 'Content-Type',
  'Cache-Control': 'no-store, no-cache, must-revalidate',
};

const UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36';
const TOP_N = 100;
const PRICE_WORKERS = 10;
const PRICE_BUDGET_MS = 12000;
const PRICE_TIMEOUT_MS = 4000;

let snapshotCache = null;

function loadSnapshot() {
  if (snapshotCache) return snapshotCache;
  const readers = [
    () => require('./data/gap.json'),
    () => require('../docs/gap.json'),
    () => JSON.parse(fs.readFileSync(path.join(__dirname, 'data', 'gap.json'), 'utf8')),
    () => JSON.parse(fs.readFileSync(path.join(__dirname, '..', 'docs', 'gap.json'), 'utf8')),
  ];
  for (const read of readers) {
    try {
      snapshotCache = read();
      return snapshotCache;
    } catch (_) { /* try the next location */ }
  }
  return null;
}

function kstNow() {
  return `${new Date().toLocaleString('sv-SE', { timeZone: 'Asia/Seoul' }).replace('T', ' ').slice(0, 16)} KST`;
}

// CI가 커밋한 최신 docs/gap.json을 같은 배포에서 읽어온다(함수 번들 밖 파일 대비).
async function fetchDeployedSnapshot(req) {
  const host = String(req.headers['x-forwarded-host'] || req.headers.host || '')
    .split(',')[0]
    .trim();
  if (!host) return null;
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), 4000);
  try {
    const res = await fetch(`https://${host}/gap.json`, {
      headers: { 'User-Agent': UA },
      signal: ctrl.signal,
      cache: 'no-store',
    });
    if (!res.ok) return null;
    const json = await res.json();
    return json && Array.isArray(json.rows) ? json : null;
  } catch (_) {
    return null;
  } finally {
    clearTimeout(timer);
  }
}

function pickNewer(a, b) {
  if (!a) return b;
  if (!b) return a;
  const at = String(a.updated || '');
  const bt = String(b.updated || '');
  return bt > at ? b : a;
}

async function naverPrice(ticker) {
  const code = String(ticker || '').trim();
  if (!/^\d{5,6}$/.test(code)) return null;
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), PRICE_TIMEOUT_MS);
  try {
    const res = await fetch(`https://m.stock.naver.com/api/stock/${code}/basic`, {
      headers: { 'User-Agent': UA, Referer: 'https://m.stock.naver.com/' },
      signal: ctrl.signal,
    });
    if (!res.ok) return null;
    const json = await res.json();
    const price = Number(String(json?.closePrice ?? '').replace(/[^0-9.]/g, ''));
    return Number.isFinite(price) && price > 0 ? price : null;
  } catch (_) {
    return null;
  } finally {
    clearTimeout(timer);
  }
}

async function refreshPrices(rows) {
  const deadline = Date.now() + PRICE_BUDGET_MS;
  const out = rows.map(r => ({ ...r }));
  let cursor = 0;
  let refreshed = 0;

  async function worker() {
    while (cursor < out.length && Date.now() < deadline) {
      const row = out[cursor];
      cursor += 1;
      const price = await naverPrice(row.ticker);
      if (price != null) {
        row.price = price;
        refreshed += 1;
      }
    }
  }

  const workers = Array.from({ length: Math.min(PRICE_WORKERS, out.length) }, worker);
  await Promise.all(workers);
  return { rows: out, refreshed };
}

function recalcGap(rows) {
  return rows
    .map(row => {
      const price = Number(row.price);
      const target = Number(row.target);
      if (!Number.isFinite(price) || price <= 0 || !Number.isFinite(target)) return row;
      return { ...row, gap: Math.round(((target - price) / price) * 10000) / 100 };
    })
    .sort((a, b) => (Number(b.gap) || -Infinity) - (Number(a.gap) || -Infinity));
}

const handler = async (req, res) => {
  Object.entries(CORS).forEach(([k, v]) => res.setHeader(k, v));
  if (req.method === 'OPTIONS') return res.status(200).end();

  const snapshot = pickNewer(loadSnapshot(), await fetchDeployedSnapshot(req));
  if (!snapshot) {
    res.status(503).json({ error: 'gap snapshot missing (api/data/gap.json)' });
    return;
  }

  const baseRows = Array.isArray(snapshot.rows) ? snapshot.rows : [];
  let rows = baseRows;
  let pricesRefreshed = 0;
  try {
    const refreshed = await refreshPrices(baseRows);
    rows = recalcGap(refreshed.rows).slice(0, TOP_N);
    pricesRefreshed = refreshed.refreshed;
  } catch (err) {
    console.error('price refresh failed', err);
  }

  res.status(200).json({
    updated: kstNow(),
    count: rows.length,
    title: `목표주가 괴리율 Top ${rows.length} (Investing 해외)`,
    snapshotAt: snapshot.updated || null,
    windowMonths: snapshot.windowMonths || 6,
    priceSource: 'naver',
    pricesRefreshed,
    totalTargets: baseRows.length,
    refreshedTickers: 0,
    source: 'snapshot+live-price',
    rows,
    _live: true,
  });
};

handler.config = { maxDuration: 60 };
module.exports = handler;
