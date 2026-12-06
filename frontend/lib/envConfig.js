/**
 * Production env — process.env (EAS) + app.config extra (runtime fallback).
 * Never imports expo-constants at module load (Expo Go Android crash).
 * Do not hardcode cloud IPs — set EXPO_PUBLIC_DESK_API_URL for Railway/Vercel.
 */

function extra(key) {
  try {
    // eslint-disable-next-line global-require
    const { safeConstantsExtraKey } = require('./expoConstantsSafe');
    return safeConstantsExtraKey(key);
  } catch {
    return undefined;
  }
}

function stripTrailingSlash(url) {
  return String(url || '').replace(/\/$/, '');
}

function isLocalhostUrl(url) {
  return /^https?:\/\/(localhost|127\.0\.0\.1)(:\d+)?(\/|$)/i.test(String(url || '').trim());
}

export function getDeskApiUrl() {
  const fromEnv = process.env.EXPO_PUBLIC_DESK_API_URL?.trim();
  if (fromEnv) return stripTrailingSlash(fromEnv);
  const fromExtra = extra('deskApiUrl');
  if (fromExtra) return stripTrailingSlash(fromExtra);
  // Release builds must set EXPO_PUBLIC_DESK_API_URL (Railway HTTPS desk URL).
  if (typeof __DEV__ === 'undefined' || __DEV__ === false) {
    console.warn('[envConfig] EXPO_PUBLIC_DESK_API_URL missing in production build');
    return '';
  }
  return 'http://127.0.0.1:8791';
}

/**
 * Binance Futures URL for the phone. Always desk-api /v1/binance so each
 * signed-in trader gets their own keys — never the raw :8766 singleton.
 */
export function getBinanceApiUrl() {
  // eslint-disable-next-line global-require
  const { phoneBinanceUrl } = require('./deskBinanceUrl');
  const desk = getDeskApiUrl();
  const fromEnv = process.env.EXPO_PUBLIC_BINANCE_API_URL?.trim();
  const fromExtra = extra('binanceApiUrl');
  const preferred = phoneBinanceUrl(desk, fromEnv || fromExtra || '');
  if (preferred) return preferred;
  if (typeof __DEV__ === 'undefined' || __DEV__ === false) return '';
  return 'http://127.0.0.1:8766';
}

export function getDeskApiKey() {
  return process.env.EXPO_PUBLIC_DESK_API_KEY?.trim() || extra('deskApiKey') || '';
}

/** Optional direct-bridge token when BRIDGE_TOKEN is set on Python API (LAN dev). */
export function getBridgeToken() {
  return process.env.EXPO_PUBLIC_BRIDGE_TOKEN?.trim() || extra('bridgeToken') || '';
}

export function isDeskRemote() {
  if (process.env.EXPO_PUBLIC_DESK_LOCAL === '1') return false;
  if (process.env.EXPO_PUBLIC_DESK_REMOTE === '1') return true;
  return extra('deskRemote') !== '0';
}

export function isVpsDeployed() {
  const binance = getBinanceApiUrl();
  const desk = getDeskApiUrl();
  return !isLocalhostUrl(binance) || !isLocalhostUrl(desk);
}

export function envDiagnostics() {
  return {
    deskApiUrl: getDeskApiUrl(),
    binanceApiUrl: getBinanceApiUrl(),
    hasDeskKey: !!getDeskApiKey(),
    deskRemote: isDeskRemote(),
    vpsDeployed: isVpsDeployed(),
    dev: typeof __DEV__ !== 'undefined' ? __DEV__ : false,
  };
}
