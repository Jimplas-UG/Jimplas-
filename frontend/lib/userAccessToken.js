/**
 * The signed-in user's access JWT, kept in memory for Binance calls through desk-api.
 * desk-api routes /v1/binance/* to this user's Binance worker (owner keeps the singleton desk).
 * AuthContext keeps this in step with its session state, including token refreshes.
 */
let current = '';
let waiters = [];

export function setUserAccessToken(token) {
  current = typeof token === 'string' ? token.trim() : '';
  if (current && waiters.length) {
    const w = waiters;
    waiters = [];
    w.forEach((fn) => fn(current));
  }
}

/** Resolves with the token once sign-in has loaded (or '' after timeoutMs). Lets Binance calls made
 *  at app start wait for the login instead of going out without it and getting 401. */
export function waitForUserAccessToken(timeoutMs = 8000) {
  if (current) return Promise.resolve(current);
  return new Promise((resolve) => {
    const done = (t) => {
      clearTimeout(timer);
      resolve(t);
    };
    const timer = setTimeout(() => {
      waiters = waiters.filter((f) => f !== done);
      resolve(current);
    }, timeoutMs);
    waiters.push(done);
  });
}

export function getUserAccessToken() {
  return current;
}

/* The server rejected this token on a Binance call. AuthContext listens: it refreshes, and signs out
   only when the refresh is rejected too (e.g. a login from an old server). */
const rejectedListeners = new Set();
let lastNotify = 0;

export function onUserTokenRejected(fn) {
  rejectedListeners.add(fn);
  return () => rejectedListeners.delete(fn);
}

export function notifyUserTokenRejected() {
  const now = Date.now();
  if (now - lastNotify < 5000) return; // many parallel calls fail at once; react once
  lastNotify = now;
  rejectedListeners.forEach((fn) => {
    try {
      fn();
    } catch {
      /* ignore */
    }
  });
}
