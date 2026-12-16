import React, { useRef, useState } from 'react';
import { Alert } from 'react-native';
import { useAuth } from '../../contexts/AuthContext';
import { apiSendPhoneOtp, apiSendEmailOtp, friendlyAuthError } from '../../lib/authApi';
import AuthShell from '../../components/auth/AuthShell';
import {
  AuthButton,
  AuthField,
  AuthHeading,
  AuthLink,
  AuthNotice,
  AuthOutlineButton,
  AuthPassword,
  AuthSegment,
  AuthSwitch,
} from '../../components/auth/AuthUI';
import SocialAuthRow from '../../components/auth/SocialAuthRow';

// The server has no SMS provider yet, so phone codes are never delivered. Turn on once one is connected.
const PHONE_OTP = process.env.EXPO_PUBLIC_PHONE_OTP === '1';

export default function LoginScreen({ onRegister, onForgot, onOtp }) {
  const passwordRef = useRef(null);
  const {
    loginEmail,
    loginWithBiometric,
    loginWithOtp,
    enableBiometric,
    biometricAvailable,
    biometricEnabled,
    busy,
    error,
    setError,
  } = useAuth();

  const [mode, setMode] = useState('email');
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [phone, setPhone] = useState('');
  const [otp, setOtp] = useState('');
  const [otpSent, setOtpSent] = useState(false);
  const [localErr, setLocalErr] = useState('');

  const showErr = localErr || error;

  const onSubmitEmail = async () => {
    if (busy) return;
    setLocalErr('');
    setError('');
    const res = await loginEmail(email.trim(), password);
    if (res.ok && biometricAvailable && !biometricEnabled) {
      Alert.alert('Biometric login', 'Enable Face ID / fingerprint for faster sign-in next time?', [
        { text: 'Not now', style: 'cancel' },
        { text: 'Enable', onPress: () => void enableBiometric() },
      ]);
    }
    if (!res.ok) setLocalErr(res.error);
  };

  const onSendOtp = async () => {
    setLocalErr('');
    const target = mode === 'phone' ? phone.trim() : email.trim();
    if (!target) {
      setLocalErr(mode === 'phone' ? 'Enter your phone number' : 'Enter your email');
      return;
    }
    const res = mode === 'phone' ? await apiSendPhoneOtp(target) : await apiSendEmailOtp(target);
    if (!res.ok) {
      setLocalErr(friendlyAuthError(res.error));
      return;
    }
    setOtpSent(true);
    if (res.data?.devCode) {
      Alert.alert('Dev OTP', `Code: ${res.data.devCode}`);
    }
  };

  const onVerifyOtp = async () => {
    setLocalErr('');
    const target = phone.trim();
    const res = await loginWithOtp(target, otp.trim(), 'phone');
    if (!res.ok) {
      setLocalErr(res.error || friendlyAuthError(error));
      return;
    }
    if (biometricAvailable && !biometricEnabled) {
      Alert.alert('Biometric login', 'Enable Face ID / fingerprint for faster sign-in next time?', [
        { text: 'Not now', style: 'cancel' },
        { text: 'Enable', onPress: () => void enableBiometric() },
      ]);
    }
  };

  return (
    <AuthShell>
      <AuthHeading title="Welcome back">Sign in to your trading desk.</AuthHeading>

      {PHONE_OTP ? (
        <AuthSegment
          value={mode}
          onChange={(id) => {
            setMode(id);
            setOtpSent(false);
            setLocalErr('');
          }}
          options={[
            { id: 'email', label: 'Email' },
            { id: 'phone', label: 'Phone' },
          ]}
        />
      ) : null}

      {mode === 'email' ? (
        <>
          <AuthField
            label="Email"
            icon="mail"
            value={email}
            onChangeText={setEmail}
            autoCapitalize="none"
            autoCorrect={false}
            autoComplete="email"
            textContentType="username"
            keyboardType="email-address"
            placeholder="you@example.com"
            returnKeyType="next"
            blurOnSubmit={false}
            onSubmitEditing={() => passwordRef.current?.focus()}
          />
          <AuthPassword
            ref={passwordRef}
            value={password}
            onChangeText={setPassword}
            placeholder="Your password"
            autoComplete="current-password"
            textContentType="password"
            returnKeyType="go"
            onSubmitEditing={() => void onSubmitEmail()}
            trailing={<AuthLink title="Forgot password?" onPress={onForgot} />}
          />
          <AuthNotice>{showErr}</AuthNotice>
          <AuthButton title="Sign in" onPress={onSubmitEmail} busy={busy} />
        </>
      ) : (
        <>
          <AuthField
            label="Phone"
            icon="phone"
            value={phone}
            onChangeText={setPhone}
            keyboardType="phone-pad"
            autoComplete="tel"
            placeholder="+1 555 000 0000"
          />
          {otpSent ? (
            <AuthField
              label="Verification code"
              icon="key"
              value={otp}
              onChangeText={setOtp}
              keyboardType="number-pad"
              placeholder="6-digit code"
              maxLength={6}
            />
          ) : null}
          <AuthNotice>{showErr}</AuthNotice>
          <AuthButton
            title={otpSent ? 'Verify and sign in' : 'Send code'}
            onPress={otpSent ? onVerifyOtp : onSendOtp}
            busy={busy}
          />
        </>
      )}

      {biometricAvailable && biometricEnabled ? (
        <AuthOutlineButton
          title="Use fingerprint or face"
          icon="finger"
          onPress={() => void loginWithBiometric()}
          disabled={busy}
        />
      ) : null}

      <SocialAuthRow onError={setLocalErr} />

      <AuthSwitch text="New to Bilshenz?" action="Create account" onPress={onRegister} />
    </AuthShell>
  );
}
