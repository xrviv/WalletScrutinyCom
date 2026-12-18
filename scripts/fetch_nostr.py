#!/usr/bin/env python3
"""
Fetch every WalletScrutiny verification event (kind 30301) from Nostr, fresh, for one board run.

No backup is kept between runs: the relays are the source (Danny, 2026-12-18).

- Relays: every wss:// URL in the site's and the build server's nostr-constants.mjs
  (WalletScrutiny repo), plus --relay extras.
- Pages each relay backwards with --until until it returns nothing new
  (relays cap results per request, so one request is never enough).
- Also fetches NIP-09 deletion requests (kind 5) by the verifiers' own keys, so the board
  skips deleted events, and the verifiers' kind-0 profiles, so the board shows names.
- Writes, in --out:
    kind30301.jsonl   all kind-30301 events, deduplicated by id
    kind5.jsonl       deletion requests that point at those events
    profiles.json     {pubkey: display name} for every verifier key
    summary.json      per-relay counts and the number of WS verification events

Requires: nak on PATH.

Usage:
    python3 fetch_nostr.py --repo <WalletScrutiny checkout> --out <dir>
"""
import argparse
import datetime
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

KIND = 30301
PAGE = 500


def find_nak():
    nak = shutil.which("nak")
    if not nak:
        sys.exit("nak not found on PATH")
    return nak


def relays_from_repo(repo):
    urls = set()
    for f in ("src/nostr-constants.mjs", "external/build_server/nostr-constants.mjs"):
        p = repo / f
        if p.is_file():
            urls |= set(re.findall(r"wss://[A-Za-z0-9._:/-]+", p.read_text()))
    return sorted(u.rstrip("/") for u in urls)


def fetch_relay(nak, relay, timeout, kind=KIND, extra=()):
    """All events of `kind` one relay returns, paging backwards by created_at."""
    events, until = {}, None
    while True:
        cmd = [nak, "req", "-k", str(kind), "-l", str(PAGE), *extra]
        if until is not None:
            cmd += ["--until", str(until)]
        cmd.append(relay)
        try:
            # stdin=DEVNULL: nak reads filters from a non-terminal stdin and then returns nothing
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                                 stdin=subprocess.DEVNULL).stdout
        except subprocess.TimeoutExpired:
            break
        new, oldest = 0, None
        for line in out.splitlines():
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            if e.get("kind") != kind or "id" not in e:
                continue
            if e["id"] not in events:
                events[e["id"]] = e
                new += 1
            oldest = e["created_at"] if oldest is None else min(oldest, e["created_at"])
        if new == 0 or oldest is None or kind == 0:
            break
        until = oldest  # inclusive: same-second events are re-fetched and deduplicated
    return events


def is_ws_verification(e):
    """kind 30301 is shared with other Nostr apps; WS events carry `i` (appId) and `version`."""
    return {"i", "version"} <= {x[0] for x in e.get("tags", []) if x}


def profile_name(e):
    try:
        p = json.loads(e.get("content") or "{}")
    except json.JSONDecodeError:
        return ""
    if not isinstance(p, dict):
        return ""
    return str(p.get("display_name") or p.get("displayName") or p.get("name") or "").strip()[:40]


def dump(path, evs):
    with open(path, "w") as f:
        for e in sorted(evs.values(), key=lambda x: (x["created_at"], x["id"])):
            f.write(json.dumps(e, separators=(",", ":")) + "\n")


def main():
    ap = argparse.ArgumentParser(description="Fetch WalletScrutiny verification events (kind 30301).")
    ap.add_argument("--repo", required=True, help="WalletScrutiny checkout (for the relay list)")
    ap.add_argument("--out", required=True)
    ap.add_argument("--relay", action="append", default=[], help="extra relay (repeatable)")
    ap.add_argument("--timeout", type=int, default=60, help="seconds per request")
    args = ap.parse_args()

    nak = find_nak()
    relays = sorted(set(relays_from_repo(Path(args.repo)) + [r.rstrip("/") for r in args.relay]))
    if not relays:
        sys.exit("no relays found")
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    events, per_relay = {}, {}
    for r in relays:
        evs = fetch_relay(nak, r, args.timeout)
        per_relay[r] = len(evs)
        events.update(evs)
        print(f"  {r:40s} {len(evs):6d} events" + ("   <-- nothing returned (down or rate-limited?)" if not evs else ""))
    dump(out / "kind30301.jsonl", events)

    ws = [e for e in events.values() if is_ws_verification(e)]
    authors = sorted({e["pubkey"] for e in ws})
    extra = [a for pk in authors for a in ("-a", pk)]

    # NIP-09 deletion requests by the verifiers' own keys (a deletion only counts from the author)
    dels = {}
    for r in relays:
        for e in fetch_relay(nak, r, args.timeout, kind=5, extra=extra).values():
            refs = [x for x in e.get("tags", []) if len(x) > 1 and x[0] in ("e", "a")]
            if any(x[0] == "e" and x[1] in events or x[0] == "a" and x[1].startswith(f"{KIND}:")
                   for x in refs):
                dels[e["id"]] = e
    dump(out / "kind5.jsonl", dels)

    # kind-0 profiles: newest per key wins
    prof = {}
    for r in relays:
        for e in fetch_relay(nak, r, args.timeout, kind=0, extra=extra).values():
            if e["pubkey"] not in prof or e["created_at"] > prof[e["pubkey"]]["created_at"]:
                prof[e["pubkey"]] = e
    names = {pk: profile_name(e) for pk, e in prof.items() if profile_name(e)}
    (out / "profiles.json").write_text(json.dumps(names, indent=1, sort_keys=True) + "\n")

    summary = dict(fetched=datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
                   relays=per_relay, events=len(events), ws_events=len(ws),
                   verifiers=len(authors), profiles=len(names), deletion_requests=len(dels))
    (out / "summary.json").write_text(json.dumps(summary, indent=1) + "\n")
    print(f"\nevents: {len(events)}   WS verification events: {len(ws)}   verifiers: {len(authors)}"
          f"   names: {len(names)}   deletion requests: {len(dels)}")
    if not events:
        sys.exit("every relay returned nothing")


if __name__ == "__main__":
    main()
