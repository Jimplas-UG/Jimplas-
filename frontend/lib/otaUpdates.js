/**
 * Over-the-air updates from our own server (desk-api /v1/updates). New JS/UI published with
 * deploy/contabo/publish-update.sh reaches phones without a new APK:
 *  - on launch, and on return to the foreground (at most every 10 minutes): check and download;
 *  - the new code starts the next time the app is opened from closed. Restarting in place cut the
 *    screen to white while the user was looking at it, so the app never does that itself.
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

export async function checkAndDownloadUpdate() {
  const Updates = updatesModule();
  if (!Updates || __DEV__ || !Updates.isEnabled) return { downloaded: false, reason: 'disabled' };
  try {
    const check = await Updates.checkForUpdateAsync();
    if (!check.isAvailable) return { downloaded: false, reason: 'up_to_date' };
    const fetched = await Updates.fetchUpdateAsync();
    return fetched.isNew ? { downloaded: true } : { downloaded: false, reason: 'not_new' };
  } catch (e) {
    return { downloaded: false, reason: e instanceof Error ? e.message : String(e) };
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
    void checkAndDownloadUpdate();
    const sub = AppState.addEventListener('change', (state) => {
      if (state !== 'active') return;
      if (Date.now() - lastCheck.current < FOREGROUND_CHECK_MS) return;
      lastCheck.current = Date.now();
      void checkAndDownloadUpdate();
    });
    return () => sub.remove();
  }, []);
}
