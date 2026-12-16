import React, { useState } from 'react';
import { useAuth } from '../../contexts/AuthContext';
import { apiResendVerification, friendlyAuthError } from '../../lib/authApi';
import AuthShell from '../../components/auth/AuthShell';
import {
  AuthButton,
  AuthField,
  AuthHeading,
  AuthNotice,
  AuthOutlineButton,
} from '../../components/auth/AuthUI';

export default function VerifyEmailScreen({ onDone, initialToken = '' }) {
  const { verifyEmail, user, accessToken, busy, error, setError } = useAuth();
  const [token, setToken] = useState(initialToken);
  const [localErr, setLocalErr] = useState('');
  const [msg, setMsg] = useState('');

  const onVerify = async () => {
    setLocalErr('');
    setError('');
    const res = await verifyEmail(token.trim());
    if (!res.ok) setLocalErr(res.error);
    else {
      setMsg('Email verified successfully.');
      onDone?.();
    }
  };

  const onResend = async () => {
    if (!accessToken) return;
    setLocalErr('');
    const res = await apiResendVerification(accessToken);
    if (!res.ok) setLocalErr(friendlyAuthError(res.error));
    else if (res.data?.devLink) setMsg(`Dev link: ${res.data.devLink}`);
    else setMsg('Verification email sent.');
  };

  return (
    <AuthShell>
      <AuthHeading title="Verify your email">
        {user?.emailVerified ? 'Your email is already verified.' : 'Paste the code from your verification email.'}
      </AuthHeading>

      {!user?.emailVerified ? (
        <>
          <AuthField
            label="Verification code"
            icon="key"
            value={token}
            onChangeText={setToken}
            autoCapitalize="none"
            autoCorrect={false}
            placeholder="Paste code"
          />
          <AuthNotice>{localErr || error}</AuthNotice>
          <AuthNotice tone="ok">{msg}</AuthNotice>
          <AuthButton title="Verify email" onPress={onVerify} busy={busy} />
          <AuthOutlineButton title="Send the email again" icon="mail" onPress={onResend} />
        </>
      ) : null}
    </AuthShell>
  );
}
