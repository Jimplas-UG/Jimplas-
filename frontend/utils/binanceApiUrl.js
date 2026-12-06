import { getBinanceApiUrl, getDeskApiUrl, isVpsDeployed } from '../lib/envConfig';
import { isRawSingletonBridge } from '../lib/deskBinanceUrl';
import { getMetroLanHost, isLocalhostApiUrl, rewriteLocalhostBridgeUrl } from './bridgeLanUrl';

/** Known-dead / placeholder hosts that must never stick in AsyncStorage. */
const OBSOLETE_HOST_RE =
  /(127\.0\.0\.1|localhost|YOUR-RAILWAY|railway\.app|157\.245\.33\.42|161\.35\.112\.53)/i;

export function isObsoleteBridgeUrl(url) {
  const u = String(url || '').trim();
  if (!u) return true;
  if (isRawSingletonBridge(u)) return true;
  if (isLocalhostApiUrl(u) && !u.includes('/v1/binance')) return true;
  return OBSOLETE_HOST_RE.test(u);
}

/** Best Binance bridge URL for this device — desk /v1/binance so each APK user is isolated. */
export function getDefaultBinanceBridgeUrl(port = 8766) {
  const baked = getBinanceApiUrl();
  if (baked && !isObsoleteBridgeUrl(baked)) return baked.replace(/\/$/, '');

  const desk = getDeskApiUrl();
  if (desk && !isObsoleteBridgeUrl(desk)) {
    return `${desk.replace(/\/$/, '')}/v1/binance`;
  }

  const lan = getMetroLanHost();
  if (lan) return `http://${lan}:8791/v1/binance`;

  return `http://127.0.0.1:${port}`;
}

/** Best URL for this device — never use loopback on Expo Go when LAN host is known. */
export function resolveBridgeUrlForDevice(preferred = '') {
  const raw = String(preferred || '').trim();
  if (raw && !isObsoleteBridgeUrl(raw)) {
    return rewriteLocalhostBridgeUrl(raw);
  }
  return rewriteLocalhostBridgeUrl(getDefaultBinanceBridgeUrl());
}

/** Candidate URLs to try when connecting — baked VPS first; localhost last (dev only). */
export function binanceBridgeUrlCandidates(preferred = '') {
  const out = [];
  const push = (u) => {
    const v = String(u || '').trim().replace(/\/$/, '');
    if (v && !out.includes(v) && !isObsoleteBridgeUrl(v)) out.push(v);
  };

  push(preferred);
  push(getDefaultBinanceBridgeUrl());

  const desk = getDeskApiUrl();
  if (desk && !isObsoleteBridgeUrl(desk)) {
    push(`${desk.replace(/\/$/, '')}/v1/binance`);
  }

  if (!isVpsDeployed()) {
    const lan = getMetroLanHost();
    if (lan) {
      push(`http://${lan}:8791/v1/binance`);
    }
  }

  return out;
}

export function formatBinanceNetworkError(message, baseUrl) {
  const msg = message ? String(message) : 'Network request failed';
  const vps = getDefaultBinanceBridgeUrl();
  const remote = vps && !isObsoleteBridgeUrl(vps);
  const hint = remote
    ? `Server bridge:\n  ${vps}\n\n` +
      `1) Sign in with your own account\n` +
      `2) Profile → paste YOUR Binance Futures API key + secret → Connect\n` +
      `3) Your book is not shared with other traders\n` +
      `Install the latest APK from the desk download page if this build is old.`
    : (() => {
        const lan = getMetroLanHost();
        const suggest = lan ? `http://${lan}:8791/v1/binance` : 'http://YOUR_PC_IP:8791/v1/binance';
        return (
          `On your PC run desk-api (npm run desk-api) and the Binance bridge.\n\n` +
          `Phone URL (same Wi‑Fi): ${suggest}\n` +
          `Sign in, then connect your own Binance key in Profile.\n` +
          `Not 127.0.0.1 — that points to the phone itself.`
        );
      })();

  if (/fetch|network|failed|ECONNREFUSED|abort|timed out/i.test(msg)) {
    return `${msg}\n\n${hint}`;
  }
  if (isLocalhostApiUrl(baseUrl) || isObsoleteBridgeUrl(baseUrl)) {
    return `${msg}\n\n${hint}`;
  }
  return msg;
}
