/**
 * Auth query for bridge WebSockets (browsers and RN cannot set headers on a WS upgrade).
 * Via desk-api: owner JWT as access_token, plus the shared key while the rollout window lasts.
 * Direct to the bridge: BRIDGE_TOKEN as token.
 */
import { getBridgeToken, getDeskApiKey } from './envConfig';
import { getUserAccessToken } from './userAccessToken';

export function withWsAuth(path, viaDesk) {
  const params = [];
  if (viaDesk) {
    const userToken = getUserAccessToken();
    if (userToken) params.push(`access_token=${encodeURIComponent(userToken)}`);
    const key = getDeskApiKey();
    if (key) params.push(`token=${encodeURIComponent(key)}`);
  } else {
    const bridgeToken = getBridgeToken();
    if (bridgeToken) params.push(`token=${encodeURIComponent(bridgeToken)}`);
  }
  if (!params.length) return path;
  return `${path}${path.includes('?') ? '&' : '?'}${params.join('&')}`;
}
