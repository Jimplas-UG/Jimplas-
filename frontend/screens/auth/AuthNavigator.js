import React, { useCallback, useState } from 'react';
import { useAuth } from '../../contexts/AuthContext';
import ForgotPasswordScreen from './ForgotPasswordScreen';
import LoginScreen from './LoginScreen';
import RegisterScreen from './RegisterScreen';
import VerifyEmailScreen from './VerifyEmailScreen';

export default function AuthNavigator() {
  const { setError } = useAuth();
  const [screen, showScreen] = useState('login');
  // An error belongs to the screen it happened on.
  const setScreen = useCallback(
    (name) => {
      setError('');
      showScreen(name);
    },
    [setError],
  );
  const [resetToken, setResetToken] = useState('');
  const [verifyToken, setVerifyToken] = useState('');

  if (screen === 'register') {
    return <RegisterScreen onLogin={() => setScreen('login')} />;
  }
  if (screen === 'forgot') {
    return <ForgotPasswordScreen onLogin={() => setScreen('login')} initialToken={resetToken} />;
  }
  if (screen === 'verify') {
    return <VerifyEmailScreen onDone={() => setScreen('login')} initialToken={verifyToken} />;
  }
  return (
    <LoginScreen
      onRegister={() => setScreen('register')}
      onForgot={() => setScreen('forgot')}
      onOtp={() => setScreen('login')}
    />
  );
}
