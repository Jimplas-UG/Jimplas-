# Move Bilshenz DigitalOcean → Contabo

This is a **host shift**. Strategy stays `short_first_v1` / `band_20_40` (15m ≥5% + 0.7% retrace, 24h +20–40%, TP 10 / SL 8, hedges off, $100 partition). Trading stays **off** on Contabo until you order the cutover.

**Never run both servers with `SCANNER_EXEC=1`.** Two bots on one API key double-trade.

Current phone/app target stays DigitalOcean `159.223.29.223` until `retarget_app.py --apply` and an APK rebuild.

## 1. Create the Contabo VPS

| Setting | Value |
|---|---|
| Location | **Germany** (Nuremberg or Düsseldorf). Not US St. Louis — Binance returns 451/403 |
| Image | Ubuntu 24.04 |
| Size | At least **4 vCPU / 8 GB RAM / 100 GB**. Cloud VPS 10 is enough |
| IPv4 | The public IPv4 Contabo emails you |
| Login | `root` + the emailed password, then install your SSH key |

In the Contabo panel firewall (if you turn it on), allow TCP **22**, **8766**, **8791**. If the panel firewall is off, `install-contabo.sh` still opens those ports with `ufw`.

Add this machine's IPv4 to the Binance API-key IP allow-list **before** cutover. Keep the DigitalOcean IP on the list until the old box is stopped.

## 2. First SSH (your PC)

```powershell
# replace with the Contabo IPv4
ssh root@CONTABO_IP
```

Install the same public key used for DigitalOcean (`~/.ssh/id_ed25519.pub`), then disable password login.

## 3. Build and upload (your PC)

```powershell
python deploy/contabo/make_bundle.py
scp deploy/contabo/dist/bilshenz-contabo-*.tar.gz deploy/contabo/install-contabo.sh root@CONTABO_IP:~/
```

The bundle is built from the working tree (allow-listed paths only). Secrets are refused.

## 4. Install (Contabo)

```bash
sudo bash ~/install-contabo.sh ~/bilshenz-contabo-*.tar.gz
```

This installs code, venv, Node, systemd units, ufw, logrotate, and runs `run_all_tests.py`. It **does not start the bot**. `SCANNER_EXEC` is forced to `0`.

## 5. Copy settings from DigitalOcean (if SSH there still works)

On DigitalOcean:

```bash
# The user accounts (users.json, refresh tokens) live in the code tree on DigitalOcean — include them.
sudo tar -czf ~/bilshenz-state.tgz /etc/bilshenz.env /var/lib/bilshenz /opt/bilshenz/backend/auth/data
```

Copy that archive to Contabo, then:

```bash
sudo tar -xzf ~/bilshenz-state.tgz -C /
sudo chmod 600 /etc/bilshenz.env
sudo bash /opt/bilshenz/deploy/contabo/pin-live-env.sh
rm ~/bilshenz-state.tgz
```

`pin-live-env.sh` keeps secrets and `BINANCE_TESTNET` as copied, forces trading off, and pins live `band_20_40` knobs so an old `SCANNER_INVALIDATION_PCT=6.5` cannot override TP10/SL8.

### Where the data lives on Contabo

`pin-live-env.sh` points every data store at `/var/lib/bilshenz` (mode 700), outside the code tree, so redeploys never touch it. It also moves the user accounts there from `/opt/bilshenz/backend/auth/data` once.

| Store | Path |
|---|---|
| User accounts, refresh tokens (`AUTH_DATA_DIR`) | `/var/lib/bilshenz/auth/` |
| Saved Binance login, AES-256-GCM (`BINANCE_SESSION_FILE`) | `/var/lib/bilshenz/binance-session.json` |
| Scanner risk / halt state (`SCANNER_RISK_CONFIG_PATH`) | `/var/lib/bilshenz/scanner-risk.json`, plus `scanner-cooldowns.json` beside it |
| Trade history cache, REST ban state, bridge lock | `/var/lib/bilshenz/*.json`, `bilshenz-bridge.lock` |
| PostgreSQL (multi-user Phase 1, not installed yet) | on this host, `/var/lib/postgresql/16/main`, listening on 127.0.0.1 only |
| Secrets | `/etc/bilshenz.env` (mode 600) |
| Logs | `/var/log/bilshenz/` |

Back up `/etc/bilshenz.env` and `/var/lib/bilshenz` off the server; together they are the whole state. `preflight.sh` fails if any store points elsewhere.

### Phase 0 settings (security)

Set these in `/etc/bilshenz.env` before the first start (see `docs/multi-user/02-PHASE0-ROLLOUT.md`):
- `SESSION_ENC_KEY`: at least 32 random characters.
  - If you copied DigitalOcean's file, keep its value.
  - If it was shorter than 32 characters, set a new one and log in once from the app.
- `BINANCE_OWNER_EMAILS`: the email you sign in to the app with.
- `BINANCE_ROUTE_AUTH`: `owner_jwt_or_desk_key` until the new APK is installed, then `owner_jwt`.

If DigitalOcean SSH is still closed, do **not** invent keys. Recreate `/etc/bilshenz.env` from the template and fill the six secrets from your password manager. `SESSION_ENC_KEY` must match the old server or the phone cannot decrypt the saved login.

## 6. Check, then start with trading off

```bash
sudo bash /opt/bilshenz/deploy/contabo/preflight.sh
sudo systemctl start bilshenz-binance-api bilshenz-desk-api
sudo bash /opt/bilshenz/deploy/ubuntu/healthcheck.sh
sudo tail -f /var/log/bilshenz/binance-api.log
```

From your PC, with trading still off:

```powershell
$env:VPS_HOST="CONTABO_IP"
python deploy/contabo/probe-host.py
```

Preflight must show Binance `fapi` HTTP 200 from this IP. 451/403 means the VPS is in a blocked region — rebuild in Germany.

## 7. Point the phone app (after Contabo is healthy)

```powershell
python deploy/contabo/retarget_app.py CONTABO_IP
python deploy/contabo/retarget_app.py CONTABO_IP --apply
```

Then rebuild the APK. The installed app keeps talking to DigitalOcean until the new APK is installed.

Later deploys:

```powershell
$env:VPS_HOST="CONTABO_IP"
python deploy/scripts/deploy-band-20-40.py
```

## 8. Cut over (only when you order it)

1. Confirm DigitalOcean is flat (close from the app; do not flatten unless you ask).
2. Stop DigitalOcean for good:
   `sudo systemctl stop bilshenz-binance-api bilshenz-desk-api && sudo systemctl disable bilshenz-binance-api bilshenz-desk-api`
3. Confirm Binance shows no extra worker and the book matches what you expect.
4. On Contabo:
   `sudo bash /opt/bilshenz/deploy/contabo/arm-trading.sh on --old-server-stopped --book-flat`
5. Remove the DigitalOcean IP from the Binance key allow-list.

**Trading off:** `sudo bash /opt/bilshenz/deploy/contabo/arm-trading.sh off`  
Blocks new entries. Open pairs still need managing or closing from the app.

**Roll back:** arm off on Contabo, stop its services, re-enable DigitalOcean, put its IP back on the Binance allow-list. Keep DigitalOcean for a week before deleting the droplet.

## Not done by this folder

- No Contabo IP is baked in yet
- Phone URLs still point at `159.223.29.223`
- Trading is not armed
- DigitalOcean is not deleted
