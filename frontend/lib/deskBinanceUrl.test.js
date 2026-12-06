const { isRawSingletonBridge, phoneBinanceUrl } = require('./deskBinanceUrl.js');

function assert(cond, msg) {
  if (!cond) throw new Error(msg);
}

assert(isRawSingletonBridge('http://159.223.29.223:8766') === true, 'raw :8766');
assert(isRawSingletonBridge('http://159.223.29.223:8791/v1/binance') === false, 'desk proxy');
assert(
  phoneBinanceUrl('http://159.223.29.223:8791', 'http://159.223.29.223:8766') ===
    'http://159.223.29.223:8791/v1/binance',
  'rewrite singleton to desk proxy',
);
assert(
  phoneBinanceUrl('http://159.223.29.223:8791', 'http://159.223.29.223:8791/v1/binance') ===
    'http://159.223.29.223:8791/v1/binance',
  'keep desk proxy',
);
console.log('OK phone Binance URL always uses desk-api /v1/binance');
