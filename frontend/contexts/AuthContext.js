import React, { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react';
import { AppState, Platform } from 'react-native';
import { onUserTokenRejected, setUserAccessToken } from '../lib/userAccessToken';
import {
  apiLoginEmail,
  apiLogout,
  apiMe,
  apiOAuthApple,
  apiOAuthGoogle,
  apiRefresh,
  apiRegister,
  apiVerifyEmail,
  apiVerifyOtp,
  extractAuthPayload,
  friendlyAuthError,
  isAuthNetworkError,
} from '../lib/authApi';
import {
  clearAuthSession,
  clearBiometricRefreshToken,
  isBiometricEnabled,
  loadAuthSession,
  loadBiometricRefreshToken,
  saveAuthSession,
  saveBiometricRefreshToken,
} from '../lib/authSession';

const AuthContext = createContext(null);

async function probeBiometricHardware() {
  if (Platform.OS === 'web') return { hw: false, enrolled: false };
  try {
    const mod = await import('expo-local-authentication');
    const hw = await mod.hasHardwareAsync();
    const enrolled = await mod.isEnrolledAsync();
    return { hw, enrolled };
  } catch {
    return { hw: false, enrolled: false };
  }
}

function isAuthRequired() {
  if (process.env.EXPO_PUBLIC_AUTH_REQUIRED === '0') return false;
  return process.env.EXPO_PUBLIC_AUTH_REQUIRED !== 'skip';
}

export function AuthProvider({ children }) {
  const [user, setUser] = useState(null);
  const [accessToken, setAccessToken] = useState('');
  const [refreshToken, setRefreshToken] = useState('');
  const [sessionPinned, setSessionPinned] = useState(false);
  const [hydrated, setHydrated] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [biometricAvailable, setBiometricAvailable] = useState(false);
  const [biometricEnabled, setBiometricEnabled] = useState(false);
  const refreshTimer = useRef(null);
  // Always the newest refresh token, so no caller refreshes with one that was already swapped.
  const refreshTokenRef = useRef('');
  const tryRefreshRef = useRef(null);

  // Binance calls through desk-api use this user's JWT so each APK login maps to their own keys.
  // Set during render, not in an effect: child screens' effects run before this provider's effects,
  // so an effect here let the first feed requests and WebSockets go out with no token (401).
  setUserAccessToken(accessToken);

  const scheduleRefresh = useCallback((expiresInSec) => {
    if (refreshTimer.current) clearTimeout(refreshTimer.current);
    const ms = Math.max(30, (Number(expiresInSec) || 14 * 60) - 60) * 1000;
    refreshTimer.current = setTimeout(() => void tryRefreshRef.current?.(), ms);
  }, []);

  const applySession = useCallback(async (payload) => {
    if (!payload) return false;
    refreshTokenRef.current = payload.refreshToken || '';
    setUserAccessToken(payload.accessToken);
    scheduleRefresh(payload.expiresIn);
    setUser(payload.user);
    setAccessToken(payload.accessToken);
    setRefreshToken(payload.refreshToken);
    setSessionPinned(true);
    setError('');
    await saveAuthSession({
      accessToken: payload.accessToken,
      refreshToken: payload.refreshToken,
      user: payload.user,
      expiresIn: payload.expiresIn,
    });
    return true;
  }, [scheduleRefresh]);

  const clearSession = useCallback(async (remote = true) => {
    if (remote && accessToken) {
      try {
        await apiLogout(accessToken, refreshToken, false);
      } catch {
        /* ignore */
      }
    }
    if (refreshTimer.current) clearTimeout(refreshTimer.current);
    refreshTokenRef.current = '';
    setUser(null);
    setAccessToken('');
    setRefreshToken('');
    setSessionPinned(false);
    setError('');
    await clearAuthSession();
  }, [accessToken, refreshToken]);

  const tryRefreshToken = useCallback(
    async (token = refreshTokenRef.current, timeoutMs = 20000) => {
      if (!token) return { ok: false, status: 0, network: true };
      const res = await apiRefresh(token, timeoutMs);
      if (res.ok) {
        const payload = extractAuthPayload(res.data);
        if (payload) {
          await applySession(payload);
          return { ok: true, status: res.status, network: false };
        }
        return { ok: false, status: res.status, network: false };
      }
      return { ok: false, status: res.status, network: isAuthNetworkError(res) };
    },
    [applySession],
  );
  tryRefreshRef.current = tryRefreshToken;

  const refreshAccess = useCallback(
    async (token, timeoutMs) => (await tryRefreshToken(token, timeoutMs)).ok,
    [tryRefreshToken],
  );

  const signInWithPayload = useCallback(
    async (res, offerBiometric = true) => {
      const payload = extractAuthPayload(res.data);
      if (!payload) {
        setError('Invalid server response');
        return { ok: false };
      }
      await applySession(payload);
      if (offerBiometric && biometricAvailable) {
        const enabled = await isBiometricEnabled();
        setBiometricEnabled(enabled);
      }
      return { ok: true, user: payload.user, dev: res.data?.verification };
    },
    [applySession, biometricAvailable],
  );

  const loginEmail = useCallback(
    async (email, password) => {
      setBusy(true);
      setError('');
      try {
        const res = await apiLoginEmail(email, password);
        if (!res.ok) {
          const msg = friendlyAuthError(res.error);
          setError(msg);
          return { ok: false, error: msg };
        }
        return await signInWithPayload(res);
      } finally {
        setBusy(false);
      }
    },
    [signInWithPayload],
  );

  const register = useCallback(
    async (payload) => {
      setBusy(true);
      setError('');
      try {
        const res = await apiRegister(payload);
        if (!res.ok) {
          const msg = friendlyAuthError(res.error);
          setError(msg);
          return { ok: false, error: msg };
        }
        return await signInWithPayload(res);
      } finally {
        setBusy(false);
      }
    },
    [signInWithPayload],
  );

  const loginGoogle = useCallback(
    async (idToken) => {
      setBusy(true);
      setError('');
      try {
        const res = await apiOAuthGoogle(idToken);
        if (!res.ok) {
          const msg = friendlyAuthError(res.error);
          setError(msg);
          return { ok: false, error: msg };
        }
        return await signInWithPayload(res);
      } finally {
        setBusy(false);
      }
    },
    [signInWithPayload],
  );

  const loginWithOtp = useCallback(
    async (target, code, channel) => {
      setBusy(true);
      setError('');
      try {
        const res = await apiVerifyOtp(target, code, channel);
        if (!res.ok) {
          const msg = friendlyAuthError(res.error);
          setError(msg);
          return { ok: false, error: msg };
        }
        return await signInWithPayload(res);
      } finally {
        setBusy(false);
      }
    },
    [signInWithPayload],
  );

  const loginApple = useCallback(
    async (idToken) => {
      setBusy(true);
      setError('');
      try {
        const res = await apiOAuthApple(idToken);
        if (!res.ok) {
          const msg = friendlyAuthError(res.error);
          setError(msg);
          return { ok: false, error: msg };
        }
        return await signInWithPayload(res);
      } finally {
        setBusy(false);
      }
    },
    [signInWithPayload],
  );

  const verifyEmail = useCallback(async (token) => {
    setBusy(true);
    setError('');
    try {
      const res = await apiVerifyEmail(token);
      if (!res.ok) {
        const msg = friendlyAuthError(res.error);
        setError(msg);
        return { ok: false, error: msg };
      }
      if (res.data?.user) setUser(res.data.user);
      return { ok: true, user: res.data.user };
    } finally {
      setBusy(false);
    }
  }, []);

  const logout = useCallback(
    async (allDevices = false) => {
      setBusy(true);
      try {
        // Tell the server in the background: the login screen must appear at once, even offline.
        if (accessToken) void apiLogout(accessToken, refreshToken, allDevices).catch(() => {});
        await clearBiometricRefreshToken();
        setBiometricEnabled(false);
        await clearSession(false);
      } finally {
        setBusy(false);
      }
    },
    [accessToken, clearSession, refreshToken],
  );

  const enableBiometric = useCallback(async () => {
    if (!refreshToken) return false;
    const ok = await saveBiometricRefreshToken(refreshToken);
    setBiometricEnabled(ok);
    return ok;
  }, [refreshToken]);

  const loginWithBiometric = useCallback(async () => {
    setBusy(true);
    setError('');
    try {
      const { hw, enrolled } = await probeBiometricHardware();
      if (!hw || !enrolled) {
        setError('Biometrics not available on this device.');
        return { ok: false };
      }
      const token = await loadBiometricRefreshToken();
      if (!token) {
        setError('Enable biometric login after your next password sign-in.');
        return { ok: false };
      }
      const res = await apiRefresh(token);
      if (!res.ok) {
        setError(friendlyAuthError(res.error, 'Biometric session expired.'));
        return { ok: false };
      }
      return await signInWithPayload(res, false);
    } finally {
      setBusy(false);
    }
  }, [signInWithPayload]);

  // A Binance call was refused because of the app login: refresh it, or sign out if the server rejects it.
  useEffect(
    () =>
      onUserTokenRejected(async () => {
        if (!refreshTokenRef.current) {
          if (accessToken) await clearSession(false);
          return false;
        }
        const r = await tryRefreshToken(undefined, 8000);
        if (!r.ok && !r.network && (r.status === 401 || r.status === 403)) await clearSession(false);
        return r.ok;
      }),
    [accessToken, tryRefreshToken, clearSession],
  );

  const refreshProfile = useCallback(async () => {
    if (!accessToken) return;
    const res = await apiMe(accessToken, 5000);
    if (res.ok && res.data?.user) {
      setUser(res.data.user);
      return;
    }
    if (res.status === 401 && refreshTokenRef.current) {
      const r = await tryRefreshToken(undefined, 5000);
      // Server rejected the saved login (e.g. new server, revoked): sign out so the user can log in again.
      if (!r.ok && !r.network && (r.status === 401 || r.status === 403)) await clearSession(false);
    }
  }, [accessToken, tryRefreshToken, clearSession]);

  const clearSessionRef = useRef(clearSession);
  clearSessionRef.current = clearSession;

  // Runs once. It used to run again after every refresh and reuse the token that had just been swapped.
  useEffect(() => {
    let cancelled = false;

    const bootstrap = async () => {
      try {
        const [{ hw, enrolled }, bioOn, stored] = await Promise.all([
          probeBiometricHardware(),
          isBiometricEnabled(),
          loadAuthSession(),
        ]);
        if (cancelled) return;
        setBiometricAvailable(hw && enrolled);
        setBiometricEnabled(bioOn);
        if (stored.refreshToken) {
          refreshTokenRef.current = stored.refreshToken;
          setRefreshToken(stored.refreshToken);
        }
        const needsRefresh =
          !!stored.refreshToken && (!stored.accessToken || !stored.expiresInSec || stored.expiresInSec < 120);
        if (stored.user) {
          setUser(stored.user);
          // An expired token would only collect 401s: Binance calls wait for the new one instead.
          if (stored.accessToken && !needsRefresh) setAccessToken(stored.accessToken);
          if (stored.loggedIn || stored.accessToken || stored.refreshToken) {
            setSessionPinned(true);
          }
        }

        if (stored.refreshToken) {
          if (needsRefresh) {
            const refreshed = await tryRefreshToken(stored.refreshToken, 8000);
            if (cancelled || refreshed.ok) return;
            if (!refreshed.network && (refreshed.status === 401 || refreshed.status === 403)) {
              // Definitive rejection (not offline): drop the dead session and show the login screen.
              await clearSessionRef.current(false);
            } else if (stored.user && stored.accessToken) {
              setAccessToken(stored.accessToken);
            }
          } else {
            scheduleRefresh(stored.expiresInSec);
          }
        } else if (stored.accessToken && stored.user) {
          const me = await apiMe(stored.accessToken, 4000);
          if (!cancelled && me.ok) setUser(me.data.user);
        }
      } catch {
        /* keep pinned local session */
      } finally {
        if (!cancelled) setHydrated(true);
      }
    };

    void bootstrap();

    return () => {
      cancelled = true;
      if (refreshTimer.current) clearTimeout(refreshTimer.current);
    };
  }, [tryRefreshToken, scheduleRefresh]);

  useEffect(() => {
    const sub = AppState.addEventListener('change', (state) => {
      if (state !== 'active' || !sessionPinned) return;
      if (accessToken) {
        void refreshProfile();
        return;
      }
      if (refreshTokenRef.current) {
        void tryRefreshToken(undefined, 8000);
      }
    });
    return () => sub.remove();
  }, [accessToken, refreshProfile, sessionPinned, tryRefreshToken]);

  const value = useMemo(
    () => ({
      user,
      accessToken,
      isAuthenticated: hydrated && sessionPinned && !!user,
      hydrated,
      busy,
      error,
      setError,
      biometricAvailable,
      biometricEnabled,
      authRequired: isAuthRequired(),
      loginEmail,
      register,
      loginGoogle,
      loginApple,
      loginWithOtp,
      loginWithBiometric,
      enableBiometric,
      logout,
      refreshProfile,
      verifyEmail,
      refreshAccess,
    }),
    [
      user,
      accessToken,
      sessionPinned,
      hydrated,
      busy,
      error,
      biometricAvailable,
      biometricEnabled,
      loginEmail,
      register,
      loginGoogle,
      loginApple,
      loginWithOtp,
      loginWithBiometric,
      enableBiometric,
      logout,
      refreshProfile,
      verifyEmail,
      refreshAccess,
    ],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth() {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error('useAuth must be used within AuthProvider');
  return ctx;
}

export function useOptionalAuth() {
  return useContext(AuthContext);
}
