#!/usr/bin/env bash
# Back up every secret/credential file BEFORE pulling the commit that untracks
# them. Run this on EVERY machine that runs SUPREME (Azure box, laptop, ...).
#
# Why: `git rm --cached` records a deletion. When you pull, git removes those
# paths from your working tree. Without a backup you lose .env and all 14
# Telethon .session files, which means the management bot will not start and
# every userbot account is signed out.
#
#   ./scripts/backup_secrets.sh            # create a backup
#   ./scripts/backup_secrets.sh --verify   # list existing backups
#
# Restore with ./scripts/restore_secrets.sh <backup-dir>
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STAMP="$(date +%Y%m%d-%H%M%S)"
DEST="${SUPREME_BACKUP_DIR:-$HOME/supreme-secrets-backup-$STAMP}"

# Paths are relative to the repo root. Keep in sync with .gitignore.
PATHS=(
  "managementbot/managementbot/.env"
  "managementbot/managementbot/cloned_bots.json"
  "managementbot/managementbot/cookies.txt"
  "managementbot/managementbot/sudo_users.json"
  "managementbot/managementbot/tenant_photos.json"
  "managementbot/managementbot/data.db"
  "managementbot/managementbot/data/supreme.db"
)

if [ "${1:-}" = "--verify" ]; then
  echo "Existing backups in \$HOME:"
  ls -1d "$HOME"/supreme-secrets-backup-* 2>/dev/null || echo "  (none)"
  exit 0
fi

mkdir -p "$DEST"
echo "Backing up secrets to: $DEST"
echo

copied=0
missing=0
for rel in "${PATHS[@]}"; do
  if [ -f "$ROOT/$rel" ]; then
    mkdir -p "$DEST/$(dirname "$rel")"
    cp -p "$ROOT/$rel" "$DEST/$rel"
    printf "  [OK]      %s\n" "$rel"
    copied=$((copied + 1))
  else
    printf "  [absent]  %s\n" "$rel"
    missing=$((missing + 1))
  fi
done

# Every session file, whatever it is called.
shopt -s nullglob globstar
sess=( "$ROOT"/managementbot/managementbot/sessions/*.session
       "$ROOT"/managementbot/managementbot/sessions/*.session-journal
       "$ROOT"/managementbot/managementbot/*.session )
for f in "${sess[@]}"; do
  rel="${f#"$ROOT"/}"
  mkdir -p "$DEST/$(dirname "$rel")"
  cp -p "$f" "$DEST/$rel"
  printf "  [OK]      %s\n" "$rel"
  copied=$((copied + 1))
done
shopt -u nullglob globstar

echo
echo "Copied $copied file(s); $missing expected path(s) were absent."

if [ "$copied" -eq 0 ]; then
  echo "WARNING: nothing was copied. Do NOT pull until you have located your"
  echo "         .env and sessions/ directory."
  exit 1
fi

# A backup that cannot be read back is not a backup.
if [ ! -s "$DEST/managementbot/managementbot/.env" ] && \
   ! ls "$DEST"/managementbot/managementbot/sessions/*.session >/dev/null 2>&1; then
  echo "WARNING: backup contains neither .env nor any .session file."
  exit 1
fi

chmod -R go-rwx "$DEST"
echo
echo "Permissions locked to owner-only (these are live credentials)."
echo
echo "NEXT: verify the backup opens, then pull. To restore afterwards:"
echo "  ./scripts/restore_secrets.sh $DEST"
echo
echo "A .session file is a full Telegram account takeover - it holds the auth key,"
echo "so no OTP or password is needed. Keep $DEST off shared drives, out of any"
echo "git repo, and delete it once the migration is confirmed."
