/**
 * Over-the-air updates from our own server (desk-api /v1/updates). New JS/UI published with
 * deploy/contabo/publish-update.sh reaches phones without a new APK:
 *  - on launch: check, download, restart into the new code (a second or two);
 *  - when the app returns to the foreground: same, at most every 10 minutes.
 * Native changes still need a new APK (RUNTIME_VERSION in app.config.js).
 */
import { useEffect, useRef } from 'react';
import { AppState } from 'react-native';

const FOREGROUND_CHECK_MS = 10 * 60 * 1000;

function updatesModule() {
  try {
    // eslint-disable-next-line global-require
    return require('expo-updates');
  } catch {
    return null;
  }
}

export async function checkAndApplyUpdate() {
  const Updates = updatesModule();
  if (!Updates || __DEV__ || !Updates.isEnabled) return { applied: false, reason: 'disabled' };
  try {
    const check = await Updates.checkForUpdateAsync();
    if (!check.isAvailable) return { applied: false, reason: 'up_to_date' };
    const fetched = await Updates.fetchUpdateAsync();
    if (!fetched.isNew) return { applied: false, reason: 'not_new' };
    await Updates.reloadAsync();
    return { applied: true };
  } catch (e) {
    return { applied: false, reason: e instanceof Error ? e.message : String(e) };
  }
}

/** Current running update, for the Settings screen ("embedded" = the code inside the APK). */
export function currentUpdateInfo() {
  const Updates = updatesModule();
  if (!Updates) return { id: null, createdAt: null, embedded: true, runtimeVersion: null };
  return {
    id: Updates.updateId || null,
    createdAt: Updates.createdAt ? new Date(Updates.createdAt).toISOString() : null,
    embedded: !!Updates.isEmbeddedLaunch,
    runtimeVersion: Updates.runtimeVersion || null,
  };
}

export function useOtaUpdates() {
  const lastCheck = useRef(0);
  useEffect(() => {
    lastCheck.current = Date.now();
    void checkAndApplyUpdate();
    const sub = AppState.addEventListener('change', (state) => {
      if (state !== 'active') return;
      if (Date.now() - lastCheck.current < FOREGROUND_CHECK_MS) return;
      lastCheck.current = Date.now();
      void checkAndApplyUpdate();
    });
    return () => sub.remove();
  }, []);
}
