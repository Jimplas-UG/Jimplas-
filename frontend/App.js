import React, { startTransition, useCallback, useDeferredValue, useEffect, useMemo, useState } from 'react';
import { View } from 'react-native';
import {
  SafeAreaProvider,
  SafeAreaView,
  initialWindowMetrics,
  useSafeAreaInsets,
} from 'react-native-safe-area-context';
import { hideBootSplash } from './lib/bootSplash';
import { shouldPlayOpening } from './lib/devPreview';
import AppOpeningSplash from './components/AppOpeningSplash';
import BootFallback from './components/BootFallback';
import BilshenzHeader from './components/BilshenzHeader';
import EmailVerificationBanner from './components/auth/EmailVerificationBanner';
import AuthGate from './components/auth/AuthGate';
import OnboardingGate, { useOnboardingDone } from './components/OnboardingGate';
import AppBottomNav from './components/AppBottomNav';
import ScannerScreen from './screens/ScannerScreen';
import RiskScreen from './screens/RiskScreen';
import TradeScreen from './screens/TradeScreen';
import ProfileScreen from './screens/ProfileScreen';
import { ThemeProvider, useBilshenzTheme } from './contexts/ThemeContext';
import { AuthProvider } from './contexts/AuthContext';
import { BinanceBridgeProvider, useBinanceBridge } from './contexts/BinanceBridgeContext';
import { DevPreviewProvider } from './contexts/DevPreviewContext';
import { useTickScanner } from './hooks/useTickScanner';
import { useDeskSession } from './hooks/useDeskSession';
import { useOtaUpdates } from './lib/otaUpdates';

function AppContent() {
  const { colors: C, styles } = useBilshenzTheme();
  const insets = useSafeAreaInsets();
  const { baseUrl, connected, sessionEpoch } = useBinanceBridge();
  const [tab, setTab] = useState('scanner');
  // Mount tabs on first visit only — eager warm of all four blocked the JS thread.
  const [mounted, setMounted] = useState({
    scanner: true,
    risk: false,
    trade: false,
    profile: false,
  });
  const [tradeVisited, setTradeVisited] = useState(false);

  // Instant tab switch — never wrap setTab in startTransition (that deferred the highlight).
  const onTabChange = useCallback((name) => {
    setTab(name);
    // First-visit mount and Trade bars are heavy — let the tab highlight + already-mounted
    // screen paint first; this work follows and a new tap can interrupt it.
    startTransition(() => {
      if (name === 'trade') setTradeVisited(true);
      setMounted((m) => (m[name] ? m : { ...m, [name]: true }));
    });
  }, []);
  // Screens catch up (re-render with fresh data) on the deferred tab, after the switch paints.
  const activeTab = useDeferredValue(tab);

  // Idle-warm Risk only (light). Trade/Settings mount on first tap so Home stays snappy.
  useEffect(() => {
    const t = setTimeout(() => {
      setMounted((m) => (m.risk ? m : { ...m, risk: true }));
    }, 2500);
    return () => clearTimeout(t);
  }, []);

  const hasApi = !!baseUrl?.trim();
  const deskEnabled = hasApi;
  const scannerEnabled = hasApi;

  // Keep quote WS + desk feeds alive across ALL tabs — navigation must not tear Binance down.
  // Slow REST when not on Trade/Risk so tab switches are not fighting position storms.
  const desk = useDeskSession({
    enabled: deskEnabled,
    loadBars: tradeVisited || activeTab === 'trade',
    pollTicks: true,
    pauseFeedUi: activeTab !== 'trade' && activeTab !== 'risk',
  });
  const tickScanner = useTickScanner(baseUrl, {
    enabled: scannerEnabled,
    connected,
    sessionEpoch,
    // Buffer scanner row churn off Home/Trade so tab switches stay instant.
    pauseUi: activeTab !== 'scanner' && activeTab !== 'trade',
  });

  const { done: onboardingDone, markDone: markOnboardingDone } = useOnboardingDone();

  const pad = Math.max(16, Math.min(24, 14 + insets.left));
  const openProfile = useCallback(() => onTabChange('profile'), [onTabChange]);

  const homeAccount = useMemo(() => {
    if (!connected || !desk.brokerFeed?.account) return null;
    return desk.brokerFeed.account;
  }, [connected, desk.brokerFeed?.account]);
  const homePositions = useMemo(
    () => (connected ? desk.brokerFeed?.positions || [] : []),
    [connected, desk.brokerFeed?.positions],
  );

  const tabStyle = useCallback(
    (name) => ({
      flex: 1,
      display: tab === name ? 'flex' : 'none',
    }),
    [tab],
  );

  return (
    <SafeAreaView style={[styles.safeRoot, { backgroundColor: C.appBg }]} edges={['top', 'left', 'right']}>
      <View style={{ paddingHorizontal: pad, paddingTop: 6, paddingBottom: 10, backgroundColor: C.appBg }}>
        <BilshenzHeader />
      </View>
      <EmailVerificationBanner />

      {mounted.scanner ? (
        <View style={tabStyle('scanner')} pointerEvents={tab === 'scanner' ? 'auto' : 'none'} collapsable={false}>
          <ScannerScreen
            pad={pad}
            scanner={tickScanner}
            onOpenProfile={openProfile}
            connected={connected}
            account={homeAccount}
            positions={homePositions}
            active={activeTab === 'scanner'}
          />
        </View>
      ) : null}
      {mounted.risk ? (
        <View style={tabStyle('risk')} pointerEvents={tab === 'risk' ? 'auto' : 'none'} collapsable={false}>
          <RiskScreen pad={pad} desk={desk} onOpenProfile={openProfile} active={activeTab === 'risk'} />
        </View>
      ) : null}
      {mounted.trade ? (
        <View style={tabStyle('trade')} pointerEvents={tab === 'trade' ? 'auto' : 'none'} collapsable={false}>
          <TradeScreen
            pad={pad}
            desk={desk}
            scanner={tickScanner}
            onOpenProfile={openProfile}
            active={activeTab === 'trade'}
          />
        </View>
      ) : null}
      {mounted.profile ? (
        <View style={tabStyle('profile')} pointerEvents={tab === 'profile' ? 'auto' : 'none'} collapsable={false}>
          <ProfileScreen pad={pad} active={activeTab === 'profile'} />
        </View>
      ) : null}

      <AppBottomNav tab={tab} onChange={onTabChange} bottomInset={insets.bottom} pad={pad} />

      <OnboardingGate
        visible={onboardingDone === false}
        onComplete={markOnboardingDone}
        onOpenProfile={() => {
          onTabChange('profile');
          markOnboardingDone();
        }}
      />
    </SafeAreaView>
  );
}

class AppContentBoundary extends React.Component {
  constructor(props) {
    super(props);
    this.state = { err: null, key: 0 };
  }

  static getDerivedStateFromError(err) {
    return { err };
  }

  componentDidCatch(err) {
    hideBootSplash('content-boundary');
    console.error('[Bilshenz] AppContentBoundary', err?.message);
  }

  render() {
    if (this.state.err) {
      return (
        <BootFallback
          message={this.state.err?.message || 'App failed to load.'}
          onRetry={() => this.setState({ err: null, key: this.state.key + 1 })}
        />
      );
    }
    return <AppContent key={this.state.key} />;
  }
}

function AppRoot() {
  const { styles, colors: C } = useBilshenzTheme();
  return (
    <View style={[styles.appShell, { backgroundColor: C.appBg }]}>
      <AppContentBoundary />
    </View>
  );
}

export default function App() {
  const [showOpening, setShowOpening] = useState(() => shouldPlayOpening());
  useOtaUpdates();

  // With the opening logo, AppOpeningSplash hides the native splash once the logo is on screen.
  useEffect(() => {
    if (!showOpening) hideBootSplash('app-ready');
  }, [showOpening]);

  // initialMetrics: without it the provider renders nothing until it has measured the screen.
  return (
    <SafeAreaProvider initialMetrics={initialWindowMetrics} style={{ backgroundColor: '#000000' }}>
      <ThemeProvider>
        <AuthProvider>
          <DevPreviewProvider>
            <BinanceBridgeProvider>
              <AuthGate>
                <AppRoot />
              </AuthGate>
              {showOpening ? (
                <AppOpeningSplash onComplete={() => setShowOpening(false)} />
              ) : null}
            </BinanceBridgeProvider>
          </DevPreviewProvider>
        </AuthProvider>
      </ThemeProvider>
    </SafeAreaProvider>
  );
}
