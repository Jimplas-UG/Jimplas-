import React, { useEffect, useState } from 'react';
import { useAuth } from '../../contexts/AuthContext';
import AuthShell from '../../components/auth/AuthShell';
import {
  AuthButton,
  AuthCheck,
  AuthField,
  AuthHeading,
  AuthNotice,
  AuthPassword,
  AuthSwitch,
} from '../../components/auth/AuthUI';
import SocialAuthRow from '../../components/auth/SocialAuthRow';

export default function RegisterScreen({ onLogin }) {
  const { register, busy, error, setError } = useAuth();

  const [fullName, setFullName] = useState('');
  const [email, setEmail] = useState('');
  const [phone, setPhone] = useState('');
  const [password, setPassword] = useState('');
  const [confirmPassword, setConfirmPassword] = useState('');
  const [terms, setTerms] = useState(false);
  const [localErr, setLocalErr] = useState('');
  const [notice, setNotice] = useState('');

  useEffect(() => {
    if (!notice) return undefined;
    const t = setTimeout(() => setNotice(''), 3000);
    return () => clearTimeout(t);
  }, [notice]);

  const showErr = localErr || error;

  const onSubmit = async () => {
    setLocalErr('');
    setError('');
    const res = await register({
      fullName: fullName.trim(),
      email: email.trim(),
      phone: phone.trim() || undefined,
      password,
      confirmPassword,
      termsAccepted: terms,
    });
    if (!res.ok) {
      setLocalErr(res.error);
      return;
    }
    if (res.dev?.devLink) {
      setNotice(`Dev verification link: ${res.dev.devLink}`);
    } else {
      setNotice('Check your inbox for a verification link to activate your account.');
    }
  };

  return (
    <AuthShell compact>
      <AuthHeading title="Create your account">
        Then connect your own Binance Futures API. Other traders cannot see your book.
      </AuthHeading>

      <AuthField
        label="Full name"
        icon="user"
        value={fullName}
        onChangeText={setFullName}
        autoComplete="name"
        placeholder="Your name"
      />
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
      <AuthField
        label="Phone (optional)"
        icon="phone"
        value={phone}
        onChangeText={setPhone}
        autoComplete="tel"
        keyboardType="phone-pad"
        placeholder="+1 555 000 0000"
      />
      <AuthPassword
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

      <AuthCheck checked={terms} onPress={() => setTerms((v) => !v)}>
        I agree to the Terms & Conditions and Privacy Policy.
      </AuthCheck>

      <AuthNotice>{showErr}</AuthNotice>
      <AuthNotice tone="info">{notice}</AuthNotice>
      <AuthButton title="Create account" onPress={onSubmit} busy={busy} disabled={!terms} />

      <SocialAuthRow onError={setLocalErr} />

      <AuthSwitch text="Already have an account?" action="Sign in" onPress={onLogin} />
    </AuthShell>
  );
}
