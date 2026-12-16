/** Building blocks for the signed-out screens — black and gold, matched to the BS mark. */
import React, { forwardRef, useId, useState } from 'react';
import { ActivityIndicator, Pressable, StyleSheet, Text, TextInput, View } from 'react-native';
import Svg, { Circle, Defs, LinearGradient, Path, Rect, Stop } from 'react-native-svg';

export const AUTH = {
  bg: '#000000',
  sheet: '#0E0E11',
  field: '#17171B',
  line: '#2A2925',
  gold: '#D8B25A',
  goldLight: '#F3DFA6',
  goldEdge: '#4A3E22',
  ink: '#171104',
  text: '#F6F2E8',
  muted: '#A39D8E',
  faint: '#7D786C',
  red: '#FF7B72',
  green: '#5CCB8A',
};

const EYE = 'M2.5 12S6 5.5 12 5.5 21.5 12 21.5 12 18 18.5 12 18.5 2.5 12 2.5 12z';
const ICONS = {
  mail: ['M4 6h16v12H4z', 'M4 7l8 6 8-6'],
  lock: ['M6 11h12v9H6z', 'M8.5 11V8a3.5 3.5 0 0 1 7 0v3'],
  user: ['M12 12a4 4 0 1 0 0-8 4 4 0 0 0 0 8z', 'M4.5 20c1-3.6 4-5 7.5-5s6.5 1.4 7.5 5'],
  phone: ['M8 3h8a1 1 0 0 1 1 1v16a1 1 0 0 1-1 1H8a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1z', 'M11 18h2'],
  key: ['M8 16a4 4 0 1 0 0-8 4 4 0 0 0 0 8z', 'M12 12h9v3.5M17.5 12v2.5'],
  eye: [EYE, 'M12 14.8a2.8 2.8 0 1 0 0-5.6 2.8 2.8 0 0 0 0 5.6z'],
  eyeOff: [EYE, 'M4 4l16 16'],
  finger: [
    'M6 18c1-2 1.3-4 1.3-6a4.7 4.7 0 0 1 9.4 0c0 1.3-.1 2.6-.3 3.8',
    'M12 12c0 3-.6 5.8-2 8.5',
    'M15.5 18.5c-.2.8-.4 1.4-.7 2',
    'M4 13.5c.2-5 3-9 8-9 4.5 0 7.5 3 7.9 7.5',
  ],
  check: ['M5 12.5l4.5 4.5L19 7.5'],
};

export function AuthIcon({ name, size = 20, color = AUTH.muted, width = 1.6 }) {
  return (
    <Svg width={size} height={size} viewBox="0 0 24 24" fill="none">
      {ICONS[name].map((d) => (
        <Path key={d} d={d} stroke={color} strokeWidth={width} strokeLinecap="round" strokeLinejoin="round" />
      ))}
    </Svg>
  );
}

export function AuthHeading({ title, children }) {
  return (
    <View style={s.heading}>
      <Text style={s.title} accessibilityRole="header">
        {title}
      </Text>
      {children ? <Text style={s.subtitle}>{children}</Text> : null}
    </View>
  );
}

export const AuthField = forwardRef(function AuthField({ label, icon, right, trailing, ...input }, ref) {
  const [focused, setFocused] = useState(false);
  return (
    <View style={s.fieldWrap}>
      <View style={s.labelRow}>
        <Text style={s.label}>{label}</Text>
        {trailing}
      </View>
      <View style={[s.field, focused && s.fieldFocused]}>
        <AuthIcon name={icon} color={focused ? AUTH.gold : AUTH.faint} />
        <TextInput
          ref={ref}
          style={s.input}
          placeholderTextColor={AUTH.faint}
          selectionColor={AUTH.gold}
          accessibilityLabel={label}
          onFocus={() => setFocused(true)}
          onBlur={() => setFocused(false)}
          {...input}
        />
        {right}
      </View>
    </View>
  );
});

function strengthOf(v) {
  return [v.length >= 8, /[a-z]/.test(v) && /[A-Z]/.test(v), /\d/.test(v), /[^A-Za-z0-9]/.test(v)].filter(Boolean)
    .length;
}
const STRENGTH = ['Too weak', 'Weak', 'Fair', 'Good', 'Strong'];

export const AuthPassword = forwardRef(function AuthPassword({ label = 'Password', showStrength, ...input }, ref) {
  const [visible, setVisible] = useState(false);
  const score = strengthOf(input.value || '');
  const tone = score >= 3 ? AUTH.green : AUTH.gold;
  return (
    <View>
      <AuthField
        ref={ref}
        label={label}
        icon="lock"
        secureTextEntry={!visible}
        autoCapitalize="none"
        autoCorrect={false}
        {...input}
        right={
          <Pressable
            onPress={() => setVisible((v) => !v)}
            hitSlop={12}
            accessibilityRole="button"
            accessibilityLabel={visible ? 'Hide password' : 'Show password'}>
            <AuthIcon name={visible ? 'eyeOff' : 'eye'} />
          </Pressable>
        }
      />
      {showStrength && input.value ? (
        <View style={s.strength}>
          {[1, 2, 3, 4].map((i) => (
            <View key={i} style={[s.strengthBar, score >= i && { backgroundColor: tone }]} />
          ))}
          <Text style={[s.strengthTxt, { color: tone }]}>{STRENGTH[score]}</Text>
        </View>
      ) : null}
    </View>
  );
});

/** Main action — brushed gold like the frame of the mark. */
export function AuthButton({ title, onPress, busy, disabled }) {
  const id = `g${useId().replace(/\W/g, '')}`;
  return (
    <Pressable
      onPress={onPress}
      disabled={busy || disabled}
      accessibilityRole="button"
      accessibilityState={{ disabled: !!(busy || disabled), busy: !!busy }}
      style={({ pressed }) => [s.btn, disabled && s.btnDisabled, pressed && s.pressed]}>
      <Svg style={StyleSheet.absoluteFill} width="100%" height="100%" preserveAspectRatio="none">
        <Defs>
          <LinearGradient id={id} x1="0" y1="0" x2="1" y2="1">
            <Stop offset="0" stopColor="#F3DFA6" />
            <Stop offset="0.45" stopColor="#D8B25A" />
            <Stop offset="1" stopColor="#B5883A" />
          </LinearGradient>
        </Defs>
        <Rect width="100%" height="100%" fill={`url(#${id})`} />
      </Svg>
      {busy ? <ActivityIndicator color={AUTH.ink} /> : <Text style={s.btnTxt}>{title}</Text>}
    </Pressable>
  );
}

export function AuthOutlineButton({ title, icon, onPress, disabled }) {
  return (
    <Pressable
      onPress={onPress}
      disabled={disabled}
      accessibilityRole="button"
      style={({ pressed }) => [s.outline, disabled && s.btnDisabled, pressed && s.pressed]}>
      {icon ? <AuthIcon name={icon} color={AUTH.gold} size={22} /> : null}
      <Text style={s.outlineTxt}>{title}</Text>
    </Pressable>
  );
}

export function AuthLink({ title, onPress }) {
  return (
    <Pressable onPress={onPress} hitSlop={12} accessibilityRole="button">
      <Text style={s.link}>{title}</Text>
    </Pressable>
  );
}

/** "Question? Action" line at the bottom of each screen. */
export function AuthSwitch({ text, action, onPress }) {
  return (
    <Pressable onPress={onPress} style={s.switch} accessibilityRole="button">
      <Text style={s.switchTxt}>
        {text} <Text style={s.link}>{action}</Text>
      </Text>
    </Pressable>
  );
}

export function AuthSegment({ options, value, onChange }) {
  return (
    <View style={s.segment}>
      {options.map((o) => (
        <Pressable
          key={o.id}
          onPress={() => onChange(o.id)}
          accessibilityRole="tab"
          accessibilityState={{ selected: value === o.id }}
          style={[s.segmentItem, value === o.id && s.segmentOn]}>
          <Text style={[s.segmentTxt, value === o.id && s.segmentTxtOn]}>{o.label}</Text>
        </Pressable>
      ))}
    </View>
  );
}

export function AuthNotice({ children, tone = 'error' }) {
  if (!children) return null;
  const color = tone === 'error' ? AUTH.red : tone === 'ok' ? AUTH.green : AUTH.goldLight;
  return (
    <View style={s.notice} accessibilityLiveRegion="polite">
      <Text style={[s.noticeTxt, { color }]}>{children}</Text>
    </View>
  );
}

export function AuthCheck({ checked, onPress, children }) {
  return (
    <Pressable
      style={s.check}
      onPress={onPress}
      accessibilityRole="checkbox"
      accessibilityState={{ checked: !!checked }}>
      <View style={[s.box, checked && s.boxOn]}>
        {checked ? <AuthIcon name="check" size={15} color={AUTH.ink} width={2.6} /> : null}
      </View>
      <Text style={s.checkTxt}>{children}</Text>
    </Pressable>
  );
}

/** The mark's dial rings carried out past the logo, fading into black. */
export function AuthBackdrop({ size }) {
  const c = size / 2;
  return (
    <Svg width={size} height={size}>
      {[0.2, 0.275, 0.36, 0.455].map((r, i) => (
        <Circle
          key={r}
          cx={c}
          cy={c}
          r={size * r}
          stroke={AUTH.gold}
          strokeOpacity={[0.4, 0.34, 0.18, 0.14][i]}
          strokeWidth={1}
          strokeDasharray={i % 2 ? '1 7' : undefined}
          strokeLinecap="round"
          fill="none"
        />
      ))}
      {[0, 60, 120, 180, 240, 300].map((deg) => {
        const a = ((deg - 90) * Math.PI) / 180;
        return (
          <Circle
            key={deg}
            cx={c + Math.cos(a) * size * 0.36}
            cy={c + Math.sin(a) * size * 0.36}
            r={1.8}
            fill={AUTH.gold}
            fillOpacity={0.6}
          />
        );
      })}
    </Svg>
  );
}

const s = StyleSheet.create({
  heading: { marginBottom: 22 },
  title: { color: AUTH.text, fontSize: 26, fontWeight: '700', letterSpacing: -0.3 },
  subtitle: { color: AUTH.muted, fontSize: 14, lineHeight: 21, marginTop: 6 },
  fieldWrap: { marginBottom: 16 },
  labelRow: { flexDirection: 'row', justifyContent: 'space-between', alignItems: 'center', marginBottom: 8 },
  label: { color: AUTH.muted, fontSize: 13, fontWeight: '600' },
  field: {
    flexDirection: 'row',
    alignItems: 'center',
    gap: 12,
    minHeight: 54,
    paddingHorizontal: 16,
    borderRadius: 14,
    borderWidth: 1,
    borderColor: AUTH.line,
    backgroundColor: AUTH.field,
  },
  fieldFocused: { borderColor: AUTH.gold },
  input: { flex: 1, minWidth: 0, color: AUTH.text, fontSize: 16, paddingVertical: 14 },
  strength: { flexDirection: 'row', alignItems: 'center', gap: 5, marginTop: -6, marginBottom: 16 },
  strengthBar: { flex: 1, height: 3, borderRadius: 2, backgroundColor: AUTH.line },
  strengthTxt: { fontSize: 12, fontWeight: '600', width: 62, textAlign: 'right' },
  btn: {
    minHeight: 54,
    marginTop: 8,
    borderRadius: 14,
    overflow: 'hidden',
    alignItems: 'center',
    justifyContent: 'center',
    backgroundColor: AUTH.gold,
  },
  btnTxt: { color: AUTH.ink, fontSize: 16, fontWeight: '700' },
  btnDisabled: { opacity: 0.4 },
  pressed: { opacity: 0.82 },
  outline: {
    minHeight: 54,
    marginTop: 12,
    borderRadius: 14,
    borderWidth: 1,
    borderColor: AUTH.goldEdge,
    flexDirection: 'row',
    gap: 10,
    alignItems: 'center',
    justifyContent: 'center',
  },
  outlineTxt: { color: AUTH.goldLight, fontSize: 15, fontWeight: '600' },
  link: { color: AUTH.gold, fontSize: 14, fontWeight: '600' },
  switch: { alignItems: 'center', paddingVertical: 16, marginTop: 8 },
  switchTxt: { color: AUTH.muted, fontSize: 14 },
  segment: {
    flexDirection: 'row',
    padding: 4,
    marginBottom: 18,
    borderRadius: 14,
    backgroundColor: AUTH.field,
  },
  segmentItem: { flex: 1, minHeight: 42, borderRadius: 11, alignItems: 'center', justifyContent: 'center' },
  segmentOn: { backgroundColor: '#2C2618' },
  segmentTxt: { color: AUTH.muted, fontSize: 14, fontWeight: '600' },
  segmentTxtOn: { color: AUTH.goldLight },
  notice: {
    marginBottom: 8,
    paddingVertical: 12,
    paddingHorizontal: 14,
    borderRadius: 12,
    backgroundColor: AUTH.field,
  },
  noticeTxt: { fontSize: 14, lineHeight: 20 },
  check: { flexDirection: 'row', alignItems: 'center', gap: 12, minHeight: 48, marginBottom: 6 },
  box: {
    width: 24,
    height: 24,
    borderRadius: 7,
    borderWidth: 1.5,
    borderColor: AUTH.faint,
    alignItems: 'center',
    justifyContent: 'center',
  },
  boxOn: { backgroundColor: AUTH.gold, borderColor: AUTH.gold },
  checkTxt: { flex: 1, color: AUTH.muted, fontSize: 13, lineHeight: 19 },
});
