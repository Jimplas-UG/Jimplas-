const { withAndroidStyles, AndroidConfig } = require('expo/config-plugins');

/** Expo config — production forces remote desk-api (strategy protection). */
// Bump both on every APK you hand out: the phone shows the version, and the download file is named after it.
const APP_VERSION = '1.6.1';
const VERSION_CODE = 144;
// Over-the-air updates (served by desk-api /v1/updates). Bump RUNTIME_VERSION only when native code or
// native packages change — then a new APK is needed. JS/UI changes ship with deploy/contabo/publish-update.sh.
const RUNTIME_VERSION = '1.6-native-1';
const isProd = process.env.NODE_ENV === 'production' || process.env.EAS_BUILD === 'true';
const lanIp =
  process.env.REACT_NATIVE_PACKAGER_HOSTNAME ||
  process.env.EXPO_PACKAGER_HOSTNAME ||
  '127.0.0.1';

function stripSlash(u) {
  return String(u || '').replace(/\/$/, '');
}

/** Black Android window: the default is white and flashes before the app's first frame and on a reload. */
function withBlackWindow(config) {
  return withAndroidStyles(config, (c) => {
    c.modResults = AndroidConfig.Styles.assignStylesValue(c.modResults, {
      add: true,
      parent: AndroidConfig.Styles.getAppThemeGroup(),
      name: 'android:windowBackground',
      value: '@color/splashscreen_background',
    });
    return c;
  });
}

module.exports = ({ config }) => {
  const deskApiUrl = stripSlash(process.env.EXPO_PUBLIC_DESK_API_URL || `http://${lanIp}:8791`);
  const deskApiKey = process.env.EXPO_PUBLIC_DESK_API_KEY || '';
  const binanceApiUrl = stripSlash(
    process.env.EXPO_PUBLIC_BINANCE_API_URL && String(process.env.EXPO_PUBLIC_BINANCE_API_URL).includes('/v1/binance')
      ? process.env.EXPO_PUBLIC_BINANCE_API_URL
      : `${deskApiUrl.replace(/\/$/, '')}/v1/binance`,
  );
  const bridgeToken = process.env.EXPO_PUBLIC_BRIDGE_TOKEN || '';
  const googleClientId = process.env.EXPO_PUBLIC_GOOGLE_CLIENT_ID || '';
  const appleClientId = process.env.EXPO_PUBLIC_APPLE_CLIENT_ID || '';
  const extra = {
    ...config.extra,
    deskApiUrl,
    deskApiKey,
    binanceApiUrl,
    bridgeToken,
    googleClientId,
    appleClientId,
    deskRemote: isProd ? '1' : process.env.EXPO_PUBLIC_DESK_REMOTE ?? '1',
  };
  const projectId = process.env.EAS_PROJECT_ID ?? config.extra?.eas?.projectId;
  if (projectId) {
    extra.eas = { ...(config.extra?.eas ?? {}), projectId };
  }

  const plugins = [...(config.plugins || [])];
  if (!plugins.some((p) => (Array.isArray(p) ? p[0] : p) === 'expo-local-authentication')) {
    plugins.push('expo-local-authentication');
  }
  if (!plugins.some((p) => (Array.isArray(p) ? p[0] : p) === 'expo-build-properties')) {
    plugins.push([
      'expo-build-properties',
      {
        android: {
          minSdkVersion: 24,
          targetSdkVersion: 34,
          compileSdkVersion: 35,
          usesCleartextTraffic: true,
          enableMinifyInReleaseBuilds: false,
          enableShrinkResourcesInReleaseBuilds: false,
        },
      },
    ]);
  }

  return withBlackWindow({
    ...config,
    version: APP_VERSION,
    runtimeVersion: RUNTIME_VERSION,
    updates: {
      enabled: true,
      url: `${deskApiUrl}/v1/updates/manifest`,
      // Load straight away; a downloaded update starts on the next open (lib/otaUpdates.js).
      checkAutomatically: 'ON_LOAD',
      fallbackToCacheTimeout: 0,
    },
    scheme: 'bilshenz',
    plugins,
    android: {
      ...config.android,
      package: 'com.jimplas.bilshenz',
      versionCode: VERSION_CODE,
      // Reinstalling must start clean: a restored backup brought back a dead login from the old server.
      allowBackup: false,
      permissions: ['INTERNET', 'ACCESS_NETWORK_STATE'],
      adaptiveIcon: config.android?.adaptiveIcon ?? {
        foregroundImage: './assets/adaptive-icon.png',
        backgroundColor: '#000000',
      },
    },
    extra,
  });
};
