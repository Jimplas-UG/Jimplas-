/**
 * Phones must talk to desk-api /v1/binance so the signed-in user JWT picks
 * that trader's Binance slot. Raw :8766 is the singleton operator bridge —
 * last login overwrites every other key.
 */

function stripSlash(url) {
  return String(url || '').trim().replace(/\/$/, '');
}

function isRawSingletonBridge(url) {
  const u = stripSlash(url);
  if (!u) return false;
  if (u.includes('/v1/binance')) return false;
  return /:8766(\/|$)/i.test(u);
}

/** APK / phone Binance base: always the desk proxy when a desk URL exists. */
function phoneBinanceUrl(deskUrl, binanceUrl) {
  const desk = stripSlash(deskUrl);
  const binance = stripSlash(binanceUrl);
  if (binance.includes('/v1/binance')) return binance;
  if (desk) return `${desk}/v1/binance`;
  return binance;
}

module.exports = { stripSlash, isRawSingletonBridge, phoneBinanceUrl };
