# Verification Coverage Board

A daily page that shows which WalletScrutiny wallets have a verification for their current version.

- **Page:** https://xrviv.github.io/WalletScrutinyCom/
- **When:** every day at 00:00 and 12:00 PHT (16:00 and 04:00 UTC). GitHub often starts it hours late
  (5 to 6 hours late on 2026-12-19 to 12-22).
- **How:** GitHub Actions, workflow `.github/workflows/verification-board.yml` on this fork's
  `master` branch (scheduled runs only start from the default branch). A copy is in
  `master-workflow/`; keep the two equal.
- **Manual run:** Actions tab → "Verification Coverage Board" → Run workflow,
  or `gh workflow run verification-board.yml -R xrviv/WalletScrutinyCom`.

## What it reads (public data only)

| Source | What | Script |
|---|---|---|
| WalletScrutiny GitLab `master` | `_mobile/`, `_desktop/`, `_hardware/` pages; relay list | `board_versions.py` |
| Google Play, GitHub | latest upstream version of each board app | `board_versions.py`, `version_rules.yaml` |
| Nostr relays | every WalletScrutiny verification event (kind 30301) by every verifier, NIP-09 deletions, kind-0 names | `fetch_nostr.py` |

The Nostr events are the only source of verifications. No backup is kept between runs.
A test on 2026-12-18 found that a fresh fetch loses nothing: 296 of the 297 events
that were only in the old local backup had been replaced by newer events, and the last one
had been deleted by its author.

## Safety check

If the number of WalletScrutiny verification events drops by more than 10% since the last run,
the run stops before publishing (exit 3) and yesterday's page stays up. A relay outage would
otherwise make every app look neglected. The last run's counts are in `state/last-run.json`.

## Run it by hand

```bash
git clone --depth 1 --filter=blob:none --sparse https://gitlab.com/walletscrutiny/walletScrutinyCom.git /tmp/ws
git -C /tmp/ws sparse-checkout set --no-cone /_mobile/ /_desktop/ /_hardware/ /src/nostr-constants.mjs /external/build_server/nostr-constants.mjs
pip install -r scripts/requirements.txt
scripts/run_board.sh /tmp/ws /tmp/board-work
```

Needs `nak` on `PATH` and, for GitHub lookups, `GITHUB_TOKEN`.

## Known limits

- Anyone can publish a verification event; the board counts them all. The verifier's name is
  shown on each row so a reader can tell who verified it.
- Google Play lookups can fail; the board then uses the version on the WalletScrutiny page.

History: started 2026-08-13 as a page on claude.ai, built from Danny's PC; moved here 2026-12-18.
