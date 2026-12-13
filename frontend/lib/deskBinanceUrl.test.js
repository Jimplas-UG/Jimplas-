const { isRawSingletonBridge, phoneBinanceUrl } = require('./deskBinanceUrl.js');

function assert(cond, msg) {
  if (!cond) throw new Error(msg);
}

assert(isRawSingletonBridge('http://169.58.207.186:8766') === true, 'raw :8766');
assert(isRawSingletonBridge('http://169.58.207.186:8791/v1/binance') === false, 'desk proxy');
assert(
  phoneBinanceUrl('http://169.58.207.186:8791', 'http://169.58.207.186:8766') ===
    'http://169.58.207.186:8791/v1/binance',
  'rewrite singleton to desk proxy',
);
assert(
  phoneBinanceUrl('http://169.58.207.186:8791', 'http://169.58.207.186:8791/v1/binance') ===
    'http://169.58.207.186:8791/v1/binance',
  'keep desk proxy',
);
console.log('OK phone Binance URL always uses desk-api /v1/binance');
