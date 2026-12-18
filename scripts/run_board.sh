#!/usr/bin/env bash
# run_board.sh — build the Verification Coverage Board.
# Run daily by .github/workflows/verification-board.yml (on the fork's master branch), or by hand.
#
# Usage:  scripts/run_board.sh <WalletScrutiny checkout> <work dir>
#   1. board_versions.py  latest upstream version of each board app (Google Play, GitHub)
#   2. fetch_nostr.py     every WS verification event on Nostr, fresh (no backup is kept)
#   3. safety check       stop if WS verification events dropped more than 10% since the last run
#   4. verification_board.py  build the page into <work dir>/site/index.html
#   5. state/last-run.json    counts for the next run's safety check
# Exit 3 = safety check failed: nothing to publish, yesterday's page stays up.
# GitHub token for upstream versions: $GITHUB_TOKEN (read inside Python, never argv).

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WS="$(cd "$1" && pwd)"
WORK="$(mkdir -p "$2" && cd "$2" && pwd)"
PY="${PYTHON:-python3}"
mkdir -p "$WORK/versions" "$WORK/nostr" "$WORK/out" "$WORK/site" "$ROOT/state"

echo "=== Latest upstream versions ==="
"$PY" "$ROOT/scripts/board_versions.py" --repo "$WS" --cache "$WORK/ws-data" --out "$WORK/versions"
VERSIONS="$(ls -t "$WORK"/versions/*.json | head -1)"

echo "=== Nostr verification events ==="
"$PY" "$ROOT/scripts/fetch_nostr.py" --repo "$WS" --out "$WORK/nostr"

echo "=== Safety check ==="
"$PY" - "$WORK/nostr/summary.json" "$ROOT/state/last-run.json" <<'PYEOF'
import json, sys
from pathlib import Path
now = json.loads(Path(sys.argv[1]).read_text())["ws_events"]
state = Path(sys.argv[2])
prev = json.loads(state.read_text()).get("ws_events", 0) if state.is_file() else 0
print(f"WS verification events: {now} (last run: {prev or 'none'})")
if prev and now < prev * 0.9:
    print(f"STOP: {prev - now} fewer events than the last run (more than 10%). A relay is probably "
          "down. Nothing published; yesterday's page stays up.")
    sys.exit(3)
PYEOF

echo "=== Build board ==="
"$PY" "$ROOT/scripts/verification_board.py" --repo "$WORK/ws-data" \
  --nostr "$WORK/nostr/kind30301.jsonl" --versions "$VERSIONS" --out "$WORK/out"
cp "$WORK/out/verification-coverage-board.html" "$WORK/site/index.html"
touch "$WORK/site/.nojekyll"

"$PY" - "$WORK/nostr/summary.json" "$VERSIONS" "$ROOT/state/last-run.json" <<'PYEOF'
import json, sys
from pathlib import Path
s = json.loads(Path(sys.argv[1]).read_text())
v = json.loads(Path(sys.argv[2]).read_text())
out = dict(built=s["fetched"], ws_commit=v["ws_commit"], ws_events=s["ws_events"], events=s["events"],
           verifiers=s["verifiers"], relays=s["relays"],
           version_lookups_failed=sum(bool(a["error"]) for a in v["apps"]),
           newer_upstream=sum(bool(a["differs"]) for a in v["apps"]))
Path(sys.argv[3]).write_text(json.dumps(out, indent=1) + "\n")
print(json.dumps(out, indent=1))
PYEOF
echo "Board: $WORK/site/index.html"
