#!/usr/bin/env bash
# Daily state backup: /etc/bilshenz.env + /var/lib/bilshenz (users, saved login, risk state).
# Keeps 14 days in /var/backups/bilshenz. Pull copies off the server with pull-backup.ps1 —
# DigitalOcean was lost with no off-server copy.
#   sudo bash backup.sh
set -euo pipefail
DEST=/var/backups/bilshenz
install -d -m 700 "$DEST"
STAMP="$(date -u +%Y%m%d-%H%M%S)"
OUT="$DEST/bilshenz-state-$STAMP.tgz"
PATHS=(/etc/bilshenz.env /var/lib/bilshenz)
[[ -d /var/lib/postgresql ]] && command -v pg_dumpall >/dev/null && {
  sudo -u postgres pg_dumpall > "$DEST/postgres-$STAMP.sql" 2>/dev/null && chmod 600 "$DEST/postgres-$STAMP.sql" && PATHS+=("$DEST/postgres-$STAMP.sql")
}
umask 077
tar -czf "$OUT" "${PATHS[@]}" 2>/dev/null
rm -f "$DEST"/postgres-*.sql
ln -sfn "$OUT" "$DEST/latest.tgz"
find "$DEST" -name 'bilshenz-state-*.tgz' -mtime +14 -delete
echo "BACKUP $OUT $(du -h "$OUT" | cut -f1)"
