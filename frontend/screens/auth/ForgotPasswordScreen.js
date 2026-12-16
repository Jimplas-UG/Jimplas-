import React, { useState } from 'react';
import { Alert } from 'react-native';
import { apiForgotPassword, apiResetPassword, friendlyAuthError } from '../../lib/authApi';
import AuthShell from '../../components/auth/AuthShell';
import {
  AuthButton,
  AuthField,
  AuthHeading,
  AuthNotice,
  AuthPassword,
  AuthSegment,
  AuthSwitch,
} from '../../components/auth/AuthUI';

export default function ForgotPasswordScreen({ onLogin, initialToken = '' }) {
  const [step, setStep] = useState(initialToken ? 'reset' : 'request');
  const [email, setEmail] = useState('');
  const [code, setCode] = useState('');
  const [token, setToken] = useState(initialToken);
  const [password, setPassword] = useState('');
  const [confirmPassword, setConfirmPassword] = useState('');
  const [via, setVia] = useState('email');
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState('');

  const onRequest = async () => {
    setBusy(true);
    setErr('');
    try {
      const res = await apiForgotPassword(email.trim(), via);
      if (!res.ok) {
        setErr(friendlyAuthError(res.error));
        return;
      }
      if (res.data?.devLink) Alert.alert('Dev reset link', res.data.devLink);
      if (via === 'otp') {
        setStep('reset');
        if (res.data?.devCode) Alert.alert('Dev OTP', res.data.devCode);
      } else {
        Alert.alert('Check your email', 'If an account exists, we sent reset instructions.');
        onLogin?.();
      }
    } finally {
      setBusy(false);
    }
  };

  const onReset = async () => {
    setBusy(true);
    setErr('');
    try {
      const payload = token
        ? { token, password, confirmPassword }
        : { email: email.trim(), code: code.trim(), password, confirmPassword };
      const res = await apiResetPassword(payload);
      if (!res.ok) {
        setErr(friendlyAuthError(res.error));
        return;
      }
      Alert.alert('Password updated', 'You can now sign in with your new password.');
      onLogin?.();
    } finally {
      setBusy(false);
    }
  };

  return (
    <AuthShell>
      <AuthHeading title={step === 'request' ? 'Forgot password' : 'Set a new password'}>
        {step === 'request'
          ? 'Enter your email and choose how to reset it.'
          : 'Choose a strong password you do not use elsewhere.'}
      </AuthHeading>

      {step === 'request' ? (
        <>
          <AuthField
            label="Email"
            icon="mail"
            value={email}
            onChangeText={setEmail}
            autoCapitalize="none"
            autoCorrect={false}
            autoComplete="email"
            keyboardType="email-address"
            placeholder="you@example.com"
          />
          <AuthSegment
            value={via}
            onChange={setVia}
            options={[
              { id: 'email', label: 'Email link' },
              { id: 'otp', label: '6-digit code' },
            ]}
          />
          <AuthNotice>{err}</AuthNotice>
          <AuthButton title={via === 'otp' ? 'Send code' : 'Send link'} onPress={onRequest} busy={busy} />
        </>
      ) : (
        <>
          {!token ? (
            <AuthField
              label="Reset code"
              icon="key"
              value={code}
              onChangeText={setCode}
              keyboardType="number-pad"
              placeholder="6-digit code"
              maxLength={6}
            />
          ) : null}
          <AuthPassword
            label="New password"
            value={password}
            onChangeText={setPassword}
            autoComplete="new-password"
            placeholder="At least 8 characters"
            showStrength
          />
          <AuthPassword
            label="Confirm password"
            value={confirmPassword}
            onChangeText={setConfirmPassword}
            autoComplete="new-password"
            placeholder="Repeat password"
          />
          <AuthNotice>{err}</AuthNotice>
          <AuthButton title="Update password" onPress={onReset} busy={busy} />
        </>
      )}

      <AuthSwitch text="Remembered it?" action="Sign in" onPress={onLogin} />
    </AuthShell>
  );
}
