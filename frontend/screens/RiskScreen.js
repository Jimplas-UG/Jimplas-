import React, { memo } from 'react';
import { View } from 'react-native';
import InstitutionalRiskDesk from '../components/InstitutionalRiskDesk';
import { useBilshenzTheme } from '../contexts/ThemeContext';
import { useBinanceBridge } from '../contexts/BinanceBridgeContext';

function RiskScreen({ pad, desk, onOpenProfile, active = true }) {
  const { colors: C, styles } = useBilshenzTheme();
  const { sessionExec, linkHealth, restCoolS } = useBinanceBridge();
  const {
    baseUrl,
    connected,
    brokerFeed,
    riskDesk,
    useBrokerSession,
    handleMarginModeChange,
    triggerEmergencyStop,
    resumeTrading,
  } = desk;

  return (
    <View
      style={[styles.mobileTabBody, styles.ghBody, { flex: 1, paddingHorizontal: 0, backgroundColor: C.appBg }]}
      pointerEvents={active ? 'auto' : 'none'}>
      <InstitutionalRiskDesk
        pad={pad}
        config={riskDesk.config}
        metrics={riskDesk.metrics}
        hydrated={riskDesk.hydrated}
        onConfigChange={riskDesk.updateConfig}
        onMarginModeChange={handleMarginModeChange}
        onEmergencyStop={triggerEmergencyStop}
        onResumeTrading={resumeTrading}
        brokerConnected={connected || (brokerFeed.positions?.length > 0)}
        brokerAccount={brokerFeed.account}
        brokerPositions={brokerFeed.positions || []}
        brokerPositionsStale={!!brokerFeed.positionsStale}
        brokerPositionsCoolS={brokerFeed.positionsCoolS || 0}
        brokerDeals={brokerFeed.brokerDeals || []}
        binanceBaseUrl={baseUrl}
        livePrice={brokerFeed.price}
        livePriceSymbol={brokerFeed.resolvedSymbol}
        bid={brokerFeed.bid}
        ask={brokerFeed.ask}
        onRefreshBroker={brokerFeed.refreshBrokerSnapshot}
        onRefreshAfterClose={brokerFeed.refreshAfterClose}
        onOptimisticClose={brokerFeed.applyOptimisticClose}
        onBrokerCloseMsg={(msg) => desk.setLastBrokerMsg(`Close: ${msg}`)}
        feedReady={brokerFeed.feedReady}
        feedError={brokerFeed.feedError}
        linkHealth={linkHealth}
        restCoolS={restCoolS}
        execReady={sessionExec?.canExecute === true}
        execBlock={sessionExec?.block}
        onOpenProfile={onOpenProfile}
      />
    </View>
  );
}

function riskPropsEqual(prev, next) {
  if (prev.active !== next.active || prev.pad !== next.pad || prev.onOpenProfile !== next.onOpenProfile) {
    return false;
  }
  // Hidden Risk tab: ignore live feed / mark churn so tab switches stay instant.
  if (!next.active) return true;
  return prev.desk === next.desk;
}

export default memo(RiskScreen, riskPropsEqual);
