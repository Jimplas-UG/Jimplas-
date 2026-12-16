import React, { useCallback, useEffect } from 'react';
import { StyleSheet, View } from 'react-native';
import BrandLogoSplash, { BRAND_SPLASH_MAX_MS } from './BrandLogoSplash';
import { hideBootSplash } from '../lib/bootSplash';

export const SPLASH_MAX_MS = BRAND_SPLASH_MAX_MS;

// Hide the native splash anyway if the logo never reports that it loaded.
const LOGO_WAIT_MS = 800;

/**
 * Opening overlay — shared BS logo, then home tab.
 * Dismisses the native splash only once the logo is ready to draw, so there is no empty frame between them.
 */
export default function AppOpeningSplash({ onComplete }) {
  useEffect(() => {
    const t = setTimeout(() => hideBootSplash('opening-logo-timeout'), LOGO_WAIT_MS);
    return () => clearTimeout(t);
  }, []);
  const onLogoReady = useCallback(() => {
    requestAnimationFrame(() => hideBootSplash('opening-logo-ready'));
  }, []);

  return (
    <View style={styles.overlay}>
      <BrandLogoSplash onComplete={onComplete} onLogoReady={onLogoReady} />
    </View>
  );
}

const styles = StyleSheet.create({
  overlay: {
    ...StyleSheet.absoluteFillObject,
    zIndex: 10000,
    elevation: 10000,
    backgroundColor: '#000000',
  },
});
