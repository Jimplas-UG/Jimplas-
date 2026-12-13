# Bilshenz on Contabo — full guide

Server: **169.58.207.186** (Cloud VPS 4, EU). App URL: **https://169-58-207-186.sslip.io**.
DigitalOcean is retired: it is unreachable and nothing could be copied from it, so this is a fresh start.

Strategy unchanged: `short_first_v1` / `band_20_40` (TP 10, SL 8, hedges off, $100 partition).
Trading stays **off** until step 8.

## What is different from DigitalOcean

| DigitalOcean (old) | Contabo (new) |
|---|---|
| Plain HTTP on public ports 8766 / 8791 | HTTPS only (Caddy, free certificate). Public ports: 22, 80, 443 |
| Desk key and bridge token committed in `app.json` / built into the APK | New secrets created on the server. The bridge token is never in the app |
| Desk key could open Binance routes | `BINANCE_ROUTE_AUTH=owner_jwt`: Binance needs a signed-in user |
| User accounts in the code folder, no backup | All state in `/var/lib/bilshenz`, daily backup plus a copy pulled to your PC |
| Secrets typed or copied by hand | `setup-secrets.sh` generates them and asks for the Binance key with hidden input |

## 1. Before you start (you)

1. **DigitalOcean panel:** power off and then destroy the droplet `159.223.29.223`. A bot behind a closed firewall can still trade.
2. **Binance API key** (new, or edit the old one):
   - Futures enabled, **withdrawals off**.
   - IP allow-list: `169.58.207.186` only. Remove `159.223.29.223`.
3. **This PC → server login.** Run in PowerShell, then type the root password when it asks:
   ```powershell
   type $env:USERPROFILE\.ssh\id_ed25519.pub | ssh root@169.58.207.186 "mkdir -p ~/.ssh && chmod 700 ~/.ssh && cat >> ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys"
   ssh root@169.58.207.186 "echo OK"
   ```

## 2. Upload (PC)

```powershell
cd D:\MovedFromC\Binance_BSV3.2
python deploy/contabo/make_bundle.py
scp deploy/contabo/dist/bilshenz-contabo-*.tar.gz deploy/contabo/install-contabo.sh root@169.58.207.186:~/
```

## 3. Install (server)

```bash
ssh root@169.58.207.186
bash ~/install-contabo.sh ~/bilshenz-contabo-*.tar.gz
```

This installs code, Python, Node, systemd services, Caddy HTTPS, the firewall (22/80/443), log rotation, the watchdog and daily backups. It runs the test suite and **does not start trading**.

## 4. Secrets (server, run it yourself)

```bash
bash /opt/bilshenz/deploy/contabo/setup-secrets.sh YOUR_APP_EMAIL
```

- It generates every internal secret.
- It sets your email as owner and admin, and exempts it from subscriptions.
- It asks for the Binance key and secret with hidden input, then **testnet** or **mainnet**.

Don't paste keys in chat.

## 5. Start, then check (server)

```bash
bash /opt/bilshenz/deploy/contabo/start-services.sh
bash /opt/bilshenz/deploy/contabo/preflight.sh
```

Preflight must end with `PREFLIGHT PASSED`:
- Binance returns 200 from this IP, and the clock is in sync.
- Strategy settings are fixed to band_20_40, and trading is off.
- Ports 8766, 8791 and 8770 are private; the HTTPS certificate is valid.

From the PC:

```powershell
python deploy/contabo/probe-host.py 169.58.207.186
```

Expect 22, 80 and 443 open, and 8766, 8791 and 8770 closed.

## 6. Build the app (server, 20–40 minutes the first time)

```bash
bash /opt/bilshenz/deploy/contabo/build-apk.sh
```

**Download:** open **https://169-58-207-186.sslip.io/download** on the phone.
**Install:** uninstall the old Bilshenz app first; the old app points at the dead server.

## 7. First login (phone)

1. Register or sign in with the owner email from step 4. Accounts from DigitalOcean are gone, so everyone registers again.
2. Owner: don't connect a key in the app. The bot already uses the key from step 4. Other users connect their own keys, and each gets a separate worker that never trades on its own.
3. Check that the app shows the balance and positions.

## 8. Turn trading on (only when you decide)

```bash
bash /opt/bilshenz/deploy/contabo/arm-trading.sh on --old-server-stopped --book-flat
```

**Off at any time:**
```bash
bash /opt/bilshenz/deploy/contabo/arm-trading.sh off
```
That blocks new entries. Open positions keep their TP and stop.

## Every day / later

| Task | Command |
|---|---|
| Copy backup to PC | `powershell -File deploy\contabo\pull-backup.ps1` (schedule it daily in Task Scheduler) |
| Logs | `tail -f /var/log/bilshenz/binance-api.log` · `desk-api.log` · `watchdog.log` |
| Health | `bash /opt/bilshenz/deploy/ubuntu/healthcheck.sh` |
| Update code | Repeat steps 2–3 (data in `/var/lib/bilshenz` and `/etc/bilshenz.env` is kept), then `start-services.sh` |
| Restore | `tar -xzf bilshenz-state-*.tgz -C /` on a fresh install, then `start-services.sh` |
| Own domain later | `bash https-caddy.sh app.yourdomain.com`, then `python deploy/contabo/retarget_app.py app.yourdomain.com --apply` and rebuild the APK |

## Where things live

| What | Path |
|---|---|
| Secrets | `/etc/bilshenz.env` (mode 600) |
| Users, saved login, risk state | `/var/lib/bilshenz/` (mode 700) |
| Backups (14 days) | `/var/backups/bilshenz/` |
| Code | `/opt/bilshenz/` |
| Logs | `/var/log/bilshenz/`, `/var/log/caddy/` |
| APK | `/opt/bilshenz/frontend/dist/bilshenz.apk` → `https://169-58-207-186.sslip.io/download` |

## Not on yet

- Subscriptions and payments: the code is in place, but there's no PostgreSQL, enforcement is off, and payments are sandbox only.
- The old `deploy/scripts/vps-*.py` helpers now default to Contabo. Some still contain the dead DigitalOcean keys, which no longer open anything.
