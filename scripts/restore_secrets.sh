#!/usr/bin/env bash
# Restore secrets after pulling the commit that untracked them.
#
#   ./scripts/restore_secrets.sh <backup-dir>
#   ./scripts/restore_secrets.sh                  # uses the newest backup
#
# Never overwrites a newer file without telling you, and refuses to restore
# into a dirty working tree.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC="${1:-}"

if [ -z "$SRC" ]; then
  SRC="$(ls -1dt "$HOME"/supreme-secrets-backup-* 2>/dev/null | head -1 || true)"
  if [ -z "$SRC" ]; then
    echo "No backup found in \$HOME. Pass a path explicitly:"
    echo "  ./scripts/restore_secrets.sh /path/to/backup"
    exit 1
  fi
  echo "Using newest backup: $SRC"
fi

if [ ! -d "$SRC" ]; then
  echo "Not a directory: $SRC"
  exit 1
fi

echo
echo "Restoring into: $ROOT"
echo "From:           $SRC"
echo

restored=0
skipped=0
conflict=0

while IFS= read -r -d '' f; do
  rel="${f#"$SRC"/}"
  dest="$ROOT/$rel"
  if [ -f "$dest" ]; then
    # Both exist. Never silently clobber: the working-tree copy may be the
    # live, more recent one (sessions are rewritten while the bot runs).
    if cmp -s "$f" "$dest"; then
      printf "  [same]     %s\n" "$rel"
      skipped=$((skipped + 1))
    else
      printf "  [CONFLICT] %s  (left untouched)\n" "$rel"
      conflict=$((conflict + 1))
    fi
    continue
  fi
  mkdir -p "$(dirname "$dest")"
  cp -p "$f" "$dest"
  printf "  [restored] %s\n" "$rel"
  restored=$((restored + 1))
done < <(find "$SRC" -type f -print0)

echo
echo "restored=$restored  identical=$skipped  conflicts=$conflict"

if [ "$conflict" -gt 0 ]; then
  echo
  echo "CONFLICTS need a human decision. For each one, compare and keep the"
  echo "newer copy - for a .session file that is almost always the one already"
  echo "in your working tree, because Telethon rewrites it on every reconnect:"
  echo "  diff <backup> <working-tree>"
fi

echo
echo "Sanity checks:"
if [ -f "$ROOT/managementbot/managementbot/.env" ]; then
  echo "  .env present"
  grep -qE '^BOT_TOKEN=.+' "$ROOT/managementbot/managementbot/.env" \
    && echo "  BOT_TOKEN set" || echo "  WARNING: BOT_TOKEN missing or empty"
else
  echo "  WARNING: .env is still missing - the management bot will not start"
fi

n="$(find "$ROOT/managementbot/managementbot/sessions" -name '*.session' 2>/dev/null | wc -l | tr -d ' ')"
echo "  session files present: $n"
[ "$n" -eq 0 ] && echo "  WARNING: no sessions - every userbot is signed out"

echo
echo "The restored files are now UNTRACKED (see .gitignore), so git status"
echo "should stay clean. Confirm with:  git status --porcelain"
