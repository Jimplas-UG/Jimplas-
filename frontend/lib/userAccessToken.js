/**
 * The signed-in user's access JWT, kept in memory for Binance calls through desk-api.
 * desk-api lets only the account owner reach /v1/binance/* (docs/multi-user/01-AUDIT-AND-PLAN.md, S1).
 * AuthContext keeps this in step with its session state, including token refreshes.
 */
let current = '';

export function setUserAccessToken(token) {
  current = typeof token === 'string' ? token.trim() : '';
}

export function getUserAccessToken() {
  return current;
}
