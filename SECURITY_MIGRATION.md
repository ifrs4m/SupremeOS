# Secret-file migration — read before pulling

> ## ⚠️ SUPERSEDED — do not follow the runbook below
>
> The untrack step (commit `f34a91c`) was **reverted** on the owner's explicit
> instruction. All 21 credential files are tracked again, byte-identical to
> `main`, so a plain `git pull` leaves them untouched.
>
> **You do NOT need to run `backup_secrets.sh` / `restore_secrets.sh`.** Nothing
> gets deleted, no userbot signs out, `config.validate()` keeps passing.
>
> The scripts and the runbook below are left in the tree on purpose, in case the
> untrack is ever attempted again. Treat everything below this banner as
> *conditional* — it only applies if `f34a91c` is re-applied without a
> follow-up re-add.
>
> What has **not** changed: the credentials are still in git history in
> plaintext, and the owner has chosen to accept that risk on a private repo
> (0 forks, 0 watchers). No rotation, no `git filter-repo`. If this repo is ever
> made public, forked, or shared with anyone, that decision has to be revisited
> *before* it happens — not after.

---

**21 credential files are tracked in this repository.** The PR that untracks
them is safe *if you follow the order below*. Done in the wrong order it signs
out every userbot and stops the management bot from starting.

## What is tracked

```
managementbot/managementbot/.env                     BOT_TOKEN, OWNER_ID, API keys
managementbot/managementbot/cloned_bots.json         every hosted bot TOKEN
managementbot/managementbot/cookies.txt              Instagram session cookies
managementbot/managementbot/sudo_users.json          privileged user IDs
managementbot/managementbot/tenant_photos.json
managementbot/managementbot/data.db                  users, 2FA, activation codes
managementbot/managementbot/data/supreme.db
managementbot/managementbot/sessions/*.session       14 Telethon auth keys
```

A `.session` file is **a full Telegram account takeover**. It contains the auth
key, so whoever holds it needs no OTP and no password. `cloned_bots.json` holds
bot tokens, each of which is full control of that bot.

## Why pulling is dangerous

`git rm --cached` stops tracking a file but **records a deletion** in the
commit. When you pull, git applies that deletion to your working tree:

- `.env` disappears → `config.validate()` fails → nothing starts
- `sessions/*.session` disappear → all 14 userbot accounts are signed out and
  must be re-authenticated with OTPs
- the databases disappear → users, trials, premium codes and the audit log go
  with them

Note that Telethon rewrites `.session` files constantly, so on a live machine
they will usually differ from the committed copy. Git may then refuse the pull
outright with "Your local changes would be overwritten". Either way, back up
first.

## The order

Run this on **every** machine that runs SUPREME — the Azure box and any laptop
you deploy from.

### 1. Stop the fleet

```bash
# whatever your supervisor uses; Ctrl+C in the terminal also works
pkill -f "shard.worker" ; pkill -f supreme.py
```

Stopping first matters: a running Telethon client rewrites its `.session` file,
and copying one mid-write can produce a corrupt backup.

### 2. Back up

```bash
./scripts/backup_secrets.sh
```

It copies to `~/supreme-secrets-backup-<timestamp>/` — **outside** the repo, so
no git operation can touch it — and locks permissions to owner-only. It exits
non-zero if it copied nothing, so a silent empty backup cannot pass.

Verify it yourself before continuing:

```bash
ls -l ~/supreme-secrets-backup-*/managementbot/managementbot/.env
ls -l ~/supreme-secrets-backup-*/managementbot/managementbot/sessions/ | wc -l
```

You should see your `.env` and 14 `.session` files.

### 3. Pull

```bash
git pull
```

### 4. Restore whatever the pull removed

```bash
./scripts/restore_secrets.sh
```

It picks the newest backup automatically, never clobbers a differing file
silently, and reports `[CONFLICT]` lines for you to resolve. For a `.session`
file the working-tree copy is almost always the right one to keep, because it
is the more recently used auth state.

### 5. Confirm, then start

```bash
git status --porcelain          # should be EMPTY — files are ignored now
python preflight.py             # should end "42 ok, 0 warnings, 0 failed"
./start.sh
```

`git status` being empty is the actual goal: the files are on disk and working,
but git no longer tracks or reports them.

### 6. Delete the backup once you are satisfied

```bash
rm -rf ~/supreme-secrets-backup-*
```

Do not keep it on a shared drive, and do not copy it into any git repo.

---

## What untracking does NOT do

**It does not remove the secrets from history.** Every commit before this one
still contains the plaintext `.env`, all 14 auth keys, the bot tokens and the
databases. Anyone with read access to the repository — or a clone of it — can
recover all of them with `git log -p` or `git show <old-commit>:path`.

So untracking stops *future* leakage and keeps `git status` clean. It does not
make the existing exposure go away.

If this repository was ever public, was ever pushed to a second remote, or was
ever cloned by anyone you do not fully trust, then the credentials must be
treated as compromised:

1. **Rotate first**, before any history rewrite:
   - Bot tokens: `@BotFather` → `/revoke` for every bot in `cloned_bots.json`
   - Telegram accounts: sign out all sessions (Settings → Devices), then
     re-authenticate to produce fresh `.session` files
   - Instagram: change the password, invalidating `cookies.txt`
   - Any API key in `.env` (Gemini and the rest): reissue
2. **Then purge history** with `git filter-repo`, force-push, and have every
   clone re-provisioned from scratch.
3. Rotation before purge. Purging history without rotating leaves you exposed
   to anyone who already cloned, and rewriting published history is disruptive
   enough that doing it twice is worth avoiding.

`git filter-repo` rewrites every commit SHA. Coordinate it — every clone,
every open PR and every CI cache has to be discarded and re-fetched afterwards.
That is why it is a separate, scheduled operation rather than part of this PR.

## Going forward

`.gitignore` now covers all of these patterns, so new session files, database
files and `.env` changes will not be picked up by `git add -A`. Two habits keep
it that way:

- Commit with `git add <specific paths>`, not `git add -A`, at least until you
  are used to the new ignore rules
- `preflight.py` is the gate; `./start.sh --check` runs it without starting

If a secret does get committed again, `git log --stat` on the offending commit
shows it immediately — and rotating is still the only real fix.
