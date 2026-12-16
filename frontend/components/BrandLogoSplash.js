import React, { useCallback, useEffect, useRef } from 'react';
import { Dimensions, StyleSheet } from 'react-native';
import Animated, {
  Easing,
  runOnJS,
  useAnimatedStyle,
  useSharedValue,
  withTiming,
} from 'react-native-reanimated';
import BrandLogo from './logo/BrandLogo';

const AnimatedView = Animated.View;
const { width: SCREEN_W } = Dimensions.get('window');
const LOGO_SIZE = Math.min(SCREEN_W * 0.52, 220);

const HOLD_MS = 900;
const FADE_OUT_MS = 480;
export const BRAND_SPLASH_MAX_MS = HOLD_MS + FADE_OUT_MS + 480;

/**
 * Lightweight opening: the shared gold BS logo, already visible because it takes over from the same
 * logo on the native splash, then a fade into the home tab.
 * Safe for release APKs (no heavy cinematic timeline).
 */
export default function BrandLogoSplash({ onComplete, onLogoReady }) {
  const fade = useSharedValue(1);
  const onCompleteRef = useRef(onComplete);
  onCompleteRef.current = onComplete;

  const finish = useCallback(() => {
    onCompleteRef.current?.();
  }, []);

  useEffect(() => {
    const hold = setTimeout(() => {
      fade.value = withTiming(0, { duration: FADE_OUT_MS, easing: Easing.inOut(Easing.cubic) }, (done) => {
        if (done) runOnJS(finish)();
      });
    }, HOLD_MS);
    const cap = setTimeout(finish, BRAND_SPLASH_MAX_MS);
    return () => {
      clearTimeout(hold);
      clearTimeout(cap);
    };
  }, [fade, finish]);

  const rootStyle = useAnimatedStyle(() => ({
    opacity: fade.value,
  }));

  return (
    <AnimatedView style={[styles.root, rootStyle]}>
      <BrandLogo size={LOGO_SIZE} onReady={onLogoReady} />
    </AnimatedView>
  );
}

const styles = StyleSheet.create({
  root: {
    flex: 1,
    backgroundColor: '#000000',
    alignItems: 'center',
    justifyContent: 'center',
  },
});
