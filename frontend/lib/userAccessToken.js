/**
 * The signed-in user's access JWT, kept in memory for Binance calls through desk-api.
 * desk-api routes /v1/binance/* to this user's Binance worker (owner keeps the singleton desk).
 * AuthContext keeps this in step with its session state, including token refreshes.
 */
let current = '';

export function setUserAccessToken(token) {
  current = typeof token === 'string' ? token.trim() : '';
}

export function getUserAccessToken() {
  return current;
}
