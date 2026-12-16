import React from 'react';
import { Image, StyleSheet } from 'react-native';

/** Shared BS app mark — exact launcher artwork (not SVG redraw). */
const BRAND_LOGO = require('../../assets/brand/bs-app-logo.png');

/**
 * @param {{ size?: number, style?: object, onReady?: () => void }} props  onReady: loaded, or failed to load
 */
export default function BrandLogo({ size = 120, style, onReady }) {
  return (
    <Image
      source={BRAND_LOGO}
      style={[styles.img, { width: size, height: size }, style]}
      resizeMode="contain"
      accessibilityLabel="Bilshenz"
      fadeDuration={0}
      onLoad={onReady}
      onError={onReady}
    />
  );
}

const styles = StyleSheet.create({
  img: {
    backgroundColor: 'transparent',
  },
});
