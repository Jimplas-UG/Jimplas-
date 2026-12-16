import React, { useEffect, useRef } from 'react';
import {
  Animated,
  Image,
  KeyboardAvoidingView,
  Platform,
  ScrollView,
  StyleSheet,
  Text,
  View,
  useWindowDimensions,
} from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';
import { AUTH, AuthBackdrop } from './AuthUI';

const MARK = require('../../assets/brand/bs-app-logo.png');

/** Signed-out frame: the mark on black, with the form on a sheet below. `compact` suits long forms. */
export default function AuthShell({ children, compact = false }) {
  const insets = useSafeAreaInsets();
  const { width, height } = useWindowDimensions();
  const enter = useRef(new Animated.Value(0)).current;
  const short = compact || height < 700;
  const mark = short ? 64 : 96;
  const rings = mark * 4.4;

  useEffect(() => {
    Animated.timing(enter, { toValue: 1, duration: 320, useNativeDriver: true }).start();
  }, [enter]);

  return (
    <KeyboardAvoidingView style={s.root} behavior={Platform.OS === 'ios' ? 'padding' : undefined}>
      <ScrollView
        contentContainerStyle={s.scroll}
        keyboardShouldPersistTaps="handled"
        showsVerticalScrollIndicator={false}
        bounces={false}>
        <View style={[s.hero, { paddingTop: insets.top + (short ? 24 : 52), paddingBottom: short ? 22 : 40 }]}>
          <View style={{ width: mark, height: mark }}>
            <View pointerEvents="none" style={[s.rings, { left: (mark - rings) / 2, top: (mark - rings) / 2 }]}>
              <AuthBackdrop size={rings} />
            </View>
            {/* The artwork has a black margin around its gold frame: crop to the frame. */}
            <View style={[s.mark, { width: mark, height: mark, borderRadius: mark * 0.17 }]}>
              <Image
                source={MARK}
                fadeDuration={0}
                style={{ width: mark * 1.17, height: mark * 1.17 }}
                accessibilityLabel="Bilshenz"
              />
            </View>
          </View>
          <Text style={s.brand}>BILSHENZ</Text>
        </View>

        <View style={[s.sheet, { paddingBottom: insets.bottom + 12 }, width > 560 && s.sheetWide]}>
          <Animated.View
            style={{
              opacity: enter,
              transform: [{ translateY: enter.interpolate({ inputRange: [0, 1], outputRange: [14, 0] }) }],
            }}>
            {children}
          </Animated.View>
        </View>
      </ScrollView>
    </KeyboardAvoidingView>
  );
}

const s = StyleSheet.create({
  root: { flex: 1, backgroundColor: AUTH.bg },
  scroll: { flexGrow: 1 },
  hero: { alignItems: 'center', overflow: 'hidden' },
  rings: { position: 'absolute' },
  mark: { overflow: 'hidden', alignItems: 'center', justifyContent: 'center', backgroundColor: AUTH.bg },
  // Black behind the name so the rings break around it instead of running through the letters.
  brand: {
    marginTop: 16,
    paddingVertical: 4,
    paddingLeft: 19,
    paddingRight: 12,
    color: AUTH.goldLight,
    backgroundColor: AUTH.bg,
    fontSize: 18,
    fontWeight: '600',
    letterSpacing: 7,
  },
  sheet: {
    flexGrow: 1,
    paddingTop: 28,
    paddingHorizontal: 24,
    borderTopLeftRadius: 28,
    borderTopRightRadius: 28,
    borderTopWidth: 1,
    borderTopColor: AUTH.goldEdge,
    backgroundColor: AUTH.sheet,
  },
  sheetWide: { width: 520, alignSelf: 'center' },
});
