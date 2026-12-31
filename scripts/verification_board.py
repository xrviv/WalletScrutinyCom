#!/usr/bin/env python3
"""
Verification Coverage Board generator.

Buckets every WalletScrutiny entry at `verdict: sourceavailable` + `meta: ok`
against every WalletScrutiny verification event on Nostr (kind 30301, fetched by
fetch_nostr.py), and writes a self-contained, filterable HTML page.

Since 2026-12-18 the Nostr events are the only source: local report folders are
no longer read. Run by the daily GitHub Actions workflow (see README.md).

Usage:
    python3 verification_board.py --repo <ws-data> --nostr <dir>/kind30301.jsonl \
        --versions <versions.json> --out <dir>

Requires: pyyaml
"""
import argparse
import datetime
import html
import json
import os
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

try:
    import yaml
except ImportError:
    sys.exit("pyyaml is required:  pip install --user pyyaml")

# meta values that take an entry out of scope entirely
BAD_META = {"obsolete", "deprecated", "discontinued", "defunct",
            "removed", "stale", "fewusers"}
OK_META = ("ok", "", "none")

# a report subdirectory only counts as a version if it starts with a digit
# (or v+digit); folders like docs/, fdroid/, test/, ABS-mis-verdict/ are notes.
VERDIR = re.compile(r"^v?\d")

CATS = [("desktop", "Desktop"), ("hardware", "Hardware"),
        ("android", "Android")]

# Nostr verification events (kind 30301) that count as a verification of a version.
NOSTR_VERDICTS = {"reproducible", "not_reproducible", "ftbfs"}
# event `platform` tag -> board category (desktop events carry the OS, not "desktop")
NOSTR_PLATFORM = {"android": "android", "hardware": "hardware", "linux": "desktop",
                  "windows": "desktop", "macos": "desktop", "mac": "desktop",
                  "desktop": "desktop"}
# known verifier pubkeys (hex); others are shown as a short pubkey
VERIFIERS = {
    "1f9e547c2f31942623b8ad1d07713282e8640fd8cf474e9f79f18ace8af216ed": "danny",
    "6274e238b289e1b2e98e4e6ce600dcc0cb2e2c03db9b850260ff8bdd6bbf2a45": "keraliss",
    "168b7a2cd8bb9205c3f574de540606d6f4c46717c5164f47373fdcce2b9cd335": "ABS",
    # names below from the pubkeys' kind-0 profiles (2026-10-06)
    "8287106aa4810b7205926259441735707fcc0d8de85c07b74e8245efe6468ad0": "samebytes",
    "1b4ffd35bafdd7e3f3d28855e45fbfa57a625be4d737901fc6202a0b10f8fe1f": "dannybuntu (2nd key)",
    "7cca2f0664adf8a264d8c9b260cac007b05e691d75d8dfa0879389a7e20c4aa5": "bitfinitechain",
}


NAMES = dict(VERIFIERS)


def load_profiles(path):
    """Add kind-0 profile names (profiles.json from fetch_nostr.py); VERIFIERS keeps priority."""
    p = Path(path)
    if p.is_file():
        for pk, name in json.loads(p.read_text()).items():
            NAMES.setdefault(pk, name)


def who(pk):
    return NAMES.get(pk, pk[:8])


# ----------------------------------------------------------------- helpers
VARIANT = re.compile(r"\s+-\s+|-(?=[A-Za-z])(?!(?:rc|beta|alpha|pre|dev)\b|(?:rc|beta|alpha|pre|dev)\d)", re.I)


def split_variant(v):
    """("7.14.3", "BTC only") from "7.14.3-BTC only" or "7.14.3 - BTC only"; prereleases stay whole."""
    parts = VARIANT.split(str(v), maxsplit=1)
    return (parts[0], parts[1].strip()) if len(parts) == 2 else (str(v), "")


# test builds: "13.2.6-rc1", "0.17.9-beta", Coldcard edge "6.6.1X" / "6.6.1QX"
PRERELEASE = re.compile(r"\d[-. ]?(?:rc|beta|alpha|pre|dev|[ab](?=\d))\d*(?![a-z])|\dQ?X$", re.I)


def newest_release(versions):
    """Highest version among verification labels, without edition names ("3.21.0-Universal"
    -> "3.21.0"). Test builds count only when there is nothing else."""
    named = [v for v in versions if re.match(r"\s*v?\d", v)]
    pool = [v for v in named if not PRERELEASE.search(v)] or named or list(versions)
    return split_variant(max(pool, key=lambda v: ver_key(split_variant(v)[0])))[0] if pool else ""


def verdict_status(events):
    """One word for all verdicts on one version: reproducible, mixed or failed."""
    good = [e["status"] == "reproducible" for e in events]
    return "reproducible" if all(good) else "mixed" if any(good) else "failed"


def current_results(events):
    """(counting, replaced) results for one version: for the same file (`x` tag, sha256), only
    the newest result counts, whoever published it. A result stays while it is the newest for
    at least one of its files; a result that names no file always counts."""
    newest = {}
    for e in events:
        for h in e["hashes"]:
            if h not in newest or (e["created_at"], e["id"]) > (newest[h]["created_at"], newest[h]["id"]):
                newest[h] = e
    keep = {e["id"] for e in newest.values()}
    counting = [e for e in events if not e["hashes"] or e["id"] in keep]
    return counting, [e for e in events if e["hashes"] and e["id"] not in keep]


def front_matter(p):
    t = p.read_text(encoding="utf-8", errors="replace")
    if not t.startswith("---"):
        return None
    end = t.find("\n---", 3)
    if end < 0:
        return None
    try:
        return yaml.safe_load(t[3:end])
    except Exception:
        return None


def norm_ver(v):
    """'v2.1.0' and '2.1' compare equal; front matter 'version: 31' == dir '31.0'.
    Coldcard Q: front matter '1.5.3Q' == dir '1.5.3' (edge builds like '6.6.1QX' stay distinct)."""
    if v is None:
        return ""
    s = re.sub(r"(?<=\d)[Qq]$", "", str(v).strip().lstrip("vV"))
    parts = s.split(".")
    while len(parts) > 1 and parts[-1] == "0":
        parts.pop()
    return ".".join(parts)


def ver_key(v):
    """Numeric sort key: '1.10.8' after '1.9.21', 'v1.9.21' beside '1.9.21'.

    A plain string sort put 'v…' after every digit and '1.10' before '1.9', so the
    board's "latest report" column showed an old version. A suffix such as
    '-reviewed' only breaks ties.
    """
    m = re.match(r"v?(\d+(?:\.\d+)*)(.*)", str(v).strip(), re.I)
    if not m:
        return ((), str(v))
    return (tuple(int(x) for x in m.group(1).split(".")), m.group(2))


def slug(s):
    return re.sub(r"[^a-z0-9]", "", str(s).lower())


def esc(s):
    return html.escape(str(s))


# appId slug -> report dir name, for appIds the slug rules cannot reach.
# bitBox2 -> "bitbox2", which is not a substring of "bitbox02" (the zero), so
# both real BitBox02 report dirs miss and the containment fallback lands on
# "bitbox2nova" at 7/11 = 0.64. That silently showed Nova's reports on the
# BitBox02 row until 2026-08-18.
#
# The coldcard entries point into the nested {model}/ layout described in
# build_report_index. Without them all three Coldcard rows fuzzy-matched the
# bare "coldcard" dir, which holds no version dirs of its own, so 15 reports on
# disk read as "no reports" on every board from 2026-08-13 to 2026-09-04.
# Mk4 and Mk5 share one alias on purpose: from firmware 5.5.0 onward Coinkite
# ships a single image for both devices (hw_compat 0x28 => Mk4+Mk5) and the
# reports are filed once, under mk4/.
ALIASES = {
    "hardware": {
        "bitbox2": "bitbox02",
        "coldcardmk4": "coldcard/mk4",
        "coldcardmk5": "coldcard/mk4",
        "coldcardq1": "coldcard/Q",
    },
}


# ----------------------------------------------------------------- collect
def build_report_index(reports_root):
    """platform -> {report_dir_name: [version dirs]}, plus ignored non-version dirs.

    Most apps are flat: 0-reports/{plat}/{app}/{version}/. Some are nested one
    level deeper by device model -- 0-reports/hardware/coldcard/{mk4,Q}/{version}/
    -- because one repository ships firmware for several devices on separate
    version ladders. A non-version subdir that itself holds version dirs is
    registered as its own index key "{app}/{sub}", so each model keeps its own
    version list instead of the two pooling into one. Reaching those keys is an
    ALIASES job: they exist to be pointed at explicitly, not guessed at.
    """
    index, ignored = {}, []
    if reports_root is None:
        return index, ignored
    for plat, _ in CATS:
        d = reports_root / plat
        m = {}
        if d.is_dir():
            for app in d.iterdir():
                if not app.is_dir():
                    continue
                subs = [x.name for x in app.iterdir() if x.is_dir()]
                m[app.name] = sorted((s for s in subs if VERDIR.match(s)), key=ver_key)
                for s in subs:
                    if VERDIR.match(s):
                        continue
                    deeper = [x.name for x in (app / s).iterdir() if x.is_dir()]
                    nested = sorted((x for x in deeper if VERDIR.match(x)), key=ver_key)
                    if nested:
                        m[f"{app.name}/{s}"] = nested
                        ignored += [f"{plat}/{app.name}/{s}/{x}"
                                    for x in deeper if not VERDIR.match(x)]
                    else:
                        ignored.append(f"{plat}/{app.name}/{s}")
        index[plat] = m
    return index, ignored


def find_reports(index, plat, app_id):
    """(matched dir names, union of version dirs, fuzzy?).

    Exact normalised-slug match wins. Only if there is none do we fall back to
    a containment match, and only when both slugs are >=6 chars and the shorter
    is >=60% of the longer -- otherwise 'bitcoin' swallows 'bitcoin.safe'.
    """
    idx = index.get(plat, {})
    target = slug(app_id)
    alias = ALIASES.get(plat, {}).get(target)
    if alias and alias in idx:
        return [alias], sorted(idx[alias], key=ver_key), False
    exact = [k for k in idx if slug(k) == target]
    if exact:
        return exact, sorted({v for k in exact for v in idx[k]}, key=ver_key), False
    fuzzy = []
    for k in idx:
        ks = slug(k)
        if len(ks) < 6 or len(target) < 6:
            continue
        if (ks in target or target in ks) and \
           min(len(ks), len(target)) / max(len(ks), len(target)) >= 0.6:
            fuzzy.append(k)
    if fuzzy:
        return fuzzy, sorted({v for k in fuzzy for v in idx[k]}, key=ver_key), True
    return [], [], False


def deleted_events(path):
    """Ids of kind-30301 events their author asked to delete (NIP-09, added 2026-12-05).

    Read from kind5.jsonl next to the 30301 backup. A deletion counts only when its
    author is the event's author; an `a` tag deletes that address up to the request's time.
    """
    ids, addrs = set(), {}
    p = Path(path).with_name("kind5.jsonl")
    if not p.is_file():
        return lambda e: False
    for line in p.read_text().splitlines():
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        for x in d.get("tags", []):
            if len(x) > 1 and x[0] == "e":
                ids.add((d["pubkey"], x[1]))
            elif len(x) > 1 and x[0] == "a" and x[1].split(":")[1:2] == [d["pubkey"]]:
                addrs[x[1]] = max(addrs.get(x[1], 0), d["created_at"])

    def is_deleted(e):
        if (e["pubkey"], e["id"]) in ids:
            return True
        dt = next((x[1] for x in e.get("tags", []) if len(x) > 1 and x[0] == "d"), None)
        a = f"{e.get('kind')}:{e['pubkey']}:{dt}"
        return dt is not None and a in addrs and e["created_at"] <= addrs[a]
    return is_deleted


def load_nostr(path):
    """{(category, slug(appId)): [ {version, status, who, created_at} ]} from the backup.

    kind 30301 is shared with other Nostr apps; only events with `i` (appId) and
    `version` tags and a verification status count. Replaceable events keep only
    the newest per (pubkey, d).
    """
    latest = {}
    n_all = 0
    is_deleted = deleted_events(path)
    for line in Path(path).read_text().splitlines():
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        n_all += 1
        if is_deleted(e):
            continue
        t = {}
        for x in e.get("tags", []):
            if len(x) > 1:
                t.setdefault(x[0], x[1])
        if not t.get("i") or not t.get("version"):
            continue
        key = (e["pubkey"], t.get("d") or e["id"])
        if key not in latest or e["created_at"] > latest[key]["created_at"]:
            latest[key] = dict(cat=NOSTR_PLATFORM.get((t.get("platform") or "").lower()),
                               app=slug(t["i"]), appId=t["i"], platform=t.get("platform") or "",
                               version=t["version"], status=t.get("status") or "",
                               who=who(e["pubkey"]),
                               pubkey=e["pubkey"], created_at=e["created_at"], id=e["id"],
                               hashes={x[1].lower() for x in e["tags"] if x[0] == "x" and len(x) > 1})
    idx = {}
    counted = [v for v in latest.values() if v["cat"] and v["status"] in NOSTR_VERDICTS]
    for v in counted:
        idx.setdefault((v["cat"], v["app"]), []).append(v)
    # every WS verification event, any platform or status, for the "All verifications" list
    flat = sorted(latest.values(), key=lambda v: -v["created_at"])
    return idx, n_all, len(counted), flat


def collect_rows(repo):
    rows = []
    # _mobile nests Android fields under android:. iPhone entries are
    # intentionally outside the scope of this verification board.
    for p in sorted((repo / "_mobile").glob("*.md")):
        fm = front_matter(p)
        if not fm:
            continue
        for plat in ("android",):
            blk = fm.get(plat)
            if not isinstance(blk, dict) or blk.get("verdict") != "sourceavailable":
                continue
            if str(blk.get("meta") or "").strip().lower() not in OK_META:
                continue
            rows.append(dict(cat=plat, file=p.name, title=fm.get("title", p.stem),
                             appId=str(blk.get("appId") or p.stem),
                             version=str(blk.get("version") or ""), builds=None,
                             repo=blk.get("repository") or fm.get("repository") or ""))
    # _desktop / _hardware have a top-level verdict plus a builds: array
    for plat, folder in (("desktop", "_desktop"), ("hardware", "_hardware")):
        for p in sorted((repo / folder).glob("*.md")):
            fm = front_matter(p)
            if not fm or fm.get("verdict") != "sourceavailable":
                continue
            if str(fm.get("meta") or "").strip().lower() not in OK_META:
                continue
            b = fm.get("builds")
            rows.append(dict(cat=plat, file=p.name, title=fm.get("title", p.stem),
                             appId=str(fm.get("appId") or p.stem),
                             version=str(fm.get("version") or ""),
                             builds=len(b) if isinstance(b, list) else 0,
                             repo=fm.get("repository") or ""))
    return rows


def wallet_pages(repo):
    """{(category, slug(appId)): "mobile/com.example"}: the wallets that have a page on the
    site, so a report link never points at a missing page. The address is folder + file name."""
    pages = {}
    for folder, cat in (("_mobile", "android"), ("_desktop", "desktop"), ("_hardware", "hardware")):
        for p in (repo / folder).glob("*.md"):
            fm = front_matter(p)
            blk = (fm or {}).get("android") if cat == "android" else fm
            if isinstance(blk, dict):
                app = str(blk.get("appId") or p.stem)
                pages[(cat, slug(app))] = f"{folder[1:]}/{p.stem}"
    return pages


def git_version_bumps(repo):
    """{filename: (old versions, new versions)} from the uncommitted refresh diff."""
    diff = subprocess.run(
        ["git", "-C", str(repo), "diff", "-U0", "--", "_mobile", "_desktop", "_hardware"],
        capture_output=True, text=True).stdout
    per_file, cur = {}, None
    for line in diff.splitlines():
        if line.startswith("+++ b/"):
            cur = os.path.basename(line[6:])
        elif cur and re.match(r"^[+-]\s*version:", line):
            per_file.setdefault(cur, []).append(line)
    bumped = {}
    for f, lines in per_file.items():
        old = [l.split("version:", 1)[1].strip().strip("'\"") for l in lines if l[0] == "-"]
        new = [l.split("version:", 1)[1].strip().strip("'\"") for l in lines if l[0] == "+"]
        if old and new:
            bumped[f] = (sorted(set(old)), sorted(set(new)))
    return bumped


# ----------------------------------------------------------------- render
REGRESS_TYPES = ["appimage", "flatpak", "deb", "rpm", "portable", "setup", "msi", "dmg", "zip",
                 "exe", "tarball", "tar", "jar"]


def find_regressions(path):
    """Reproducibility regressions from the Nostr backup (added 2026-11-13).

    A line is one (category, appId, desktop OS, variant, desktop artifact type). Within a
    line, a regression is a version with only not_reproducible/ftbfs verdicts that comes
    after a version with a reproducible verdict (any verifier). "Open" = failures after the
    newest reproducible version; "recovered" = failures between two reproducible versions.
    Newest verdict per (verifier, line, version); not deduplicated by `d`, since old ABS
    events share d=walletscrutiny. Desktop artifact type is read from the `output-file` name.
    """
    bad = {"not_reproducible", "ftbfs"}
    events = []
    is_deleted = deleted_events(path)
    for line in Path(path).read_text().splitlines():
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        if is_deleted(e):
            continue
        t = {}
        for x in e.get("tags", []):
            if len(x) > 1:
                t.setdefault(x[0], x[1])
        st, cat = t.get("status", ""), NOSTR_PLATFORM.get((t.get("platform") or "").lower())
        if not t.get("i") or not t.get("version") or not cat or st not in NOSTR_VERDICTS:
            continue
        # a trailing "(N)" is the Android versionCode, not a variant (Bitkey "2026.17.0 (3)")
        vc = re.match(r"\s*(.*?)\s*\((\d+)\)\s*$", t["version"])
        label, code = (vc.group(1), vc.group(2)) if vc else (t["version"].strip(), "")
        hashes = {x[1] for x in e["tags"] if x[0] == "x" and len(x) > 1}
        events.append((e, t, st, cat, label, code, hashes))
    # fused labels: ABS once wrote "2026.11.2 (1)" as "2026.11.21". Map such a label to
    # "<name> (<code>)" when an event of that label shares a file hash (`x` tag) with it.
    coded = {}
    for e, t, st, cat, label, code, hashes in events:
        if code:
            for h in hashes:
                coded.setdefault((t["i"], h), set()).add((label, code))
    for n, (e, t, st, cat, label, code, hashes) in enumerate(events):
        if code:
            continue
        for h in hashes:
            fix = next((lb for lb, c in coded.get((t["i"], h), ()) if label == lb + c), None)
            if fix:
                events[n] = (e, t, st, cat, fix, code, hashes)
                break
    latest = {}
    for e, t, st, cat, label, code, hashes in events:
        m = re.match(r"\s*v?(\d+(?:\.\d+)*)(.*)", label)
        if not m:
            continue
        parts = m.group(1).split(".")
        while len(parts) > 1 and parts[-1] == "0":
            parts.pop()
        vk = tuple(int(x) for x in parts)
        var = re.sub(r"[^a-z0-9]", "", m.group(2).lower())
        var = {"btc": "btconly", "bitcoinonly": "btconly"}.get(var, var)
        # the default firmware is labelled either way: "2.13.0-Universal" == "2.13.1",
        # "3.2.0-Multi" == "3.0.4" (Carol, 2026-11-13: Trezor Safe 7 false regression)
        var = "" if var in ("universal", "multi", "multicoin", "web3") else var
        if cat == "hardware" and not var:
            # unlabelled hardware versions (often ABS): take the edition from the cast name,
            # e.g. bitBox2_…_script_arm_btc-only.cast is BTC-only, not the default edition
            names = " ".join(x[1].lower() for x in e["tags"] if x[0] == "output-file" and len(x) > 1)
            var = ("btconly" if re.search(r"btc[-_]?only|bitcoin[-_]?only|[-_]btc[-_.]", names)
                   else "cypherpunk" if "cypherpunk" in names else "")
        typ = ""
        if cat == "desktop":
            names = " ".join(x[1].lower() for x in e["tags"] if x[0] == "output-file" and len(x) > 1)
            typ = next((k for k in REGRESS_TYPES if k in names), "")
            typ = "tar" if typ == "tarball" else typ
        lk = (cat, t["i"], (t.get("platform") or "").lower() if cat == "desktop" else "", var, typ)
        k = (e["pubkey"], lk, vk)
        if k not in latest or e["created_at"] > latest[k]["ts"]:
            latest[k] = dict(st=st, ts=e["created_at"], raw=t["version"],
                             who=who(e["pubkey"]))
    lines = {}
    for (pk, lk, vk), v in latest.items():
        lines.setdefault(lk, {}).setdefault(vk, []).append(v)
    out = []
    for lk, vers in lines.items():
        order = sorted(vers)
        good = [v for v in order if any(x["st"] == "reproducible" for x in vers[v])]
        if not good:
            continue
        failed = lambda v: all(x["st"] in bad for x in vers[v])
        after = [v for v in order if v > good[-1] and failed(v)]
        dips = [v for v in order if good[0] < v < good[-1] and failed(v)]
        if not after and not dips:
            continue
        desc = lambda v: dict(version=vers[v][0]["raw"], by=sorted(
            {f"{x['who']}: {x['st']}" for x in vers[v]}))
        out.append(dict(cat=lk[0], appId=lk[1], os=lk[2], variant=lk[3], type=lk[4],
                        open=bool(after), lastGood=desc(good[-1]),
                        failed=[desc(v) for v in (after or dips)]))
    out.sort(key=lambda r: (not r["open"], r["cat"], r["appId"].lower()))
    return out


def render_regressions(regs):
    def label(r):
        extra = " / ".join(x for x in (r["os"], r["variant"], r["type"]) if x)
        return (f'<span class="mono">{esc(r["appId"])}</span>'
                + (f' <span class="dim">{esc(extra)}</span>' if extra else ""))
    def vers(items):
        return "<br>".join(f'<span class="mono">{esc(i["version"])}</span> '
                           f'<span class="dim">{esc("; ".join(i["by"]))}</span>' for i in items)
    def rows(sub):
        return "\n".join(
            f'<tr><td class="mono">{esc(r["cat"])}</td><td>{label(r)}</td>'
            f'<td>{vers([r["lastGood"]])}</td><td>{vers(r["failed"])}</td></tr>' for r in sub)
    return rows([r for r in regs if r["open"]]), rows([r for r in regs if not r["open"]])


def render_html(rows, stats, fuzzy_notes, nobuild, branch, nostr_note="", nostr_flat=(), regs=(),
                source="refresh.sh -g", lookup_failed=(), pages={}):
    total = len(rows)
    tot_b = sum(s["bumped"] for s in stats)

    payload = [dict(cat=r["cat"], title=r["title"], appId=r["appId"], version=r["version"],
                    status=r["status"], bumped=r["bumped"], bumpFrom=r["bumpFrom"],
                    bumpTo=r["bumpTo"], fuzzy=r["fuzzy"],
                    latest=r["latest"], versionFrom=r["versionFrom"],
                    resultDate=r["resultDate"], resultId=r["resultId"], page=r["page"],
                    nReports=len(r["reportVersions"]), nNostr=r.get("nNostr", 0),
                    currentBy=r.get("currentBy", []), nReplaced=r["nReplaced"],
                    noBuild=(r["builds"] == 0), noFiles=r.get("noFiles", False))
               for r in rows]

    fuzzy_rows = "\n".join(
        f'<tr><td class="mono">{esc(r["cat"])}</td><td class="mono">{esc(r["appId"])}</td>'
        f'<td class="mono">{esc("/".join(r["reportDirs"]))}</td></tr>' for r in fuzzy_notes)
    nobuild_items = "\n".join(
        f'<li><span class="mono">{esc(r["appId"])}</span> '
        f'<span class="dim">{esc(r["cat"])}</span></li>'
        for r in sorted(nobuild, key=lambda x: (x["cat"], x["appId"])))
    lookup_note = "" if not lookup_failed else (
        '<div class="note"><h3>Version lookup failed</h3>'
        f'<p>{len(lookup_failed)} entries: the upstream version could not be read, so the board '
        'uses the version on the WalletScrutiny page, or the newest verified one if that is higher.</p><ul>'
        + "\n".join(f'<li><span class="mono">{esc(r["appId"])}</span> '
                    f'<span class="dim">{esc(r["cat"])} &middot; {esc(r["error"])}</span></li>'
                    for r in sorted(lookup_failed, key=lambda x: (x["cat"], x["appId"])))
        + "</ul></div>")

    tz = __import__("datetime").timezone.utc
    day = lambda ts: __import__("datetime").datetime.fromtimestamp(ts, tz).strftime("%Y-%m-%d")
    # compact rows: [date, platform, appId, version, status, verifier, pubkey, event id, page]
    ver_payload = [[day(v["created_at"]), v["platform"], v["appId"], v["version"], v["status"],
                    v["who"], v["pubkey"], v["id"], pages.get((v["cat"], v["app"]), "")]
                   for v in nostr_flat]

    reg_open, reg_rec = render_regressions(regs)

    return TEMPLATE.format(
        reg_open=reg_open or '<tr><td colspan="4" class="dim">None.</td></tr>',
        reg_rec=reg_rec or '<tr><td colspan="4" class="dim">None.</td></tr>',
        n_reg_open=sum(1 for r in regs if r["open"]), n_reg_rec=sum(1 for r in regs if not r["open"]),
        DATA=json.dumps(payload, separators=(",", ":")),
        VERS=json.dumps(ver_payload, separators=(",", ":")),
        n_vers=len(ver_payload),
        STATS=json.dumps(stats, separators=(",", ":")),
        branch=esc(branch), total=total, tot_b=tot_b,
        fuzzy_rows=fuzzy_rows, nobuild_items=nobuild_items, n_nobuild=len(nobuild),
        nostr_note=esc(nostr_note), source=esc(source), lookup_note=lookup_note)


TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" href="data:image/svg+xml,<svg xmlns=%22http://www.w3.org/2000/svg%22 viewBox=%220 0 100 100%22><text y=%22.9em%22 font-size=%2290%22>🔍</text></svg>">
<title>Verification Coverage Board</title>
<style>
:root {{
  --bg:#F5F7FA; --surface:#FFFFFF; --surface-2:#EEF1F6; --line:#DCE1EA; --line-soft:#E8ECF3;
  --ink:#121821; --ink-2:#3A4453; --muted:#687384;
  --accent:#2B57C4; --accent-soft:#E4EAFA; --on-accent:#FFFFFF;
  --ok:#0F7A52; --ok-bg:#DFF1E8;
  --warn:#94590A; --warn-bg:#F8ECD6;
  --gap:#A93A31; --gap-bg:#FAE3E0;
  --shadow:0 1px 2px rgba(18,24,33,.06), 0 8px 24px -16px rgba(18,24,33,.24);
}}
@media (prefers-color-scheme: dark) {{
  :root:not([data-theme="light"]) {{
    --bg:#0D1117; --surface:#151A22; --surface-2:#1B212B; --line:#262E3A; --line-soft:#1F2731;
    --ink:#E7EBF2; --ink-2:#B4BDCB; --muted:#7F8B9C;
    --accent:#7CA0FF; --accent-soft:#1B2540; --on-accent:#0D1117;
    --ok:#4FC894; --ok-bg:#123227;
    --warn:#E5AA4E; --warn-bg:#332711;
    --gap:#F0837A; --gap-bg:#331C1A;
    --shadow:0 1px 2px rgba(0,0,0,.4), 0 8px 24px -16px rgba(0,0,0,.7);
  }}
}}
:root[data-theme="dark"] {{
  --bg:#0D1117; --surface:#151A22; --surface-2:#1B212B; --line:#262E3A; --line-soft:#1F2731;
  --ink:#E7EBF2; --ink-2:#B4BDCB; --muted:#7F8B9C;
  --accent:#7CA0FF; --accent-soft:#1B2540; --on-accent:#0D1117;
  --ok:#4FC894; --ok-bg:#123227;
  --warn:#E5AA4E; --warn-bg:#332711;
  --gap:#F0837A; --gap-bg:#331C1A;
  --shadow:0 1px 2px rgba(0,0,0,.4), 0 8px 24px -16px rgba(0,0,0,.7);
}}
* {{ box-sizing:border-box; }}
body {{ background:var(--bg); color:var(--ink);
  font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
  font-size:15px; line-height:1.55; margin:0; -webkit-font-smoothing:antialiased; }}
.mono {{ font-family:ui-monospace,SFMono-Regular,"SF Mono","JetBrains Mono",Menlo,Consolas,monospace;
        font-variant-numeric:tabular-nums; }}
.wrap {{ max-width:1180px; margin:0 auto; padding:40px 24px 80px;
        display:flex; flex-direction:column; gap:34px; }}
.masthead {{ display:flex; flex-direction:column; gap:10px;
             border-bottom:1px solid var(--line); padding-bottom:24px; }}
.eyebrow {{ font-size:11px; letter-spacing:.14em; text-transform:uppercase; color:var(--muted);
            font-family:ui-monospace,SFMono-Regular,Menlo,monospace; }}
h1 {{ font-family:ui-serif,"Iowan Old Style","Source Serif 4",Georgia,serif;
      font-size:clamp(30px,4.4vw,42px); line-height:1.1; margin:0; font-weight:600;
      letter-spacing:-.015em; text-wrap:balance; }}
.lede {{ color:var(--ink-2); max-width:66ch; margin:0; }}
.lede b {{ color:var(--ink); font-weight:600; }}
.strip {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(230px,1fr)); gap:14px; }}
.stat {{ background:var(--surface); border:1px solid var(--line); border-radius:10px;
         padding:16px 18px 14px; display:flex; flex-direction:column; gap:11px;
         box-shadow:var(--shadow); }}
.stat-top {{ display:flex; align-items:baseline; justify-content:space-between; gap:8px; }}
.stat-name {{ font-size:12px; letter-spacing:.11em; text-transform:uppercase; color:var(--muted);
              font-family:ui-monospace,Menlo,monospace; }}
.stat-n {{ font-size:26px; font-weight:650; letter-spacing:-.02em;
           font-family:ui-monospace,Menlo,monospace; font-variant-numeric:tabular-nums; }}
.bar {{ display:flex; height:7px; border-radius:4px; overflow:hidden; background:var(--surface-2); }}
.bar i {{ display:block; }}
.bar .v {{ background:var(--ok); }} .bar .s {{ background:var(--warn); }} .bar .g {{ background:var(--gap); }}
.bar .m {{ background:var(--accent); }} .bar .u {{ background:var(--line); }}
.legend {{ display:flex; flex-wrap:wrap; gap:4px 14px; font-size:12px; color:var(--ink-2); }}
.legend span {{ display:inline-flex; align-items:center; gap:5px; }}
.dot {{ width:7px; height:7px; border-radius:50%; flex:none; }}
.dot.v {{ background:var(--ok); }} .dot.s {{ background:var(--warn); }} .dot.g {{ background:var(--gap); }}
.dot.m {{ background:var(--accent); }} .dot.u {{ background:var(--muted); }}
.legend .num {{ font-family:ui-monospace,Menlo,monospace; font-variant-numeric:tabular-nums;
                font-weight:600; color:var(--ink); }}
section {{ display:flex; flex-direction:column; gap:14px; }}
h2 {{ font-family:ui-serif,"Iowan Old Style",Georgia,serif; font-size:22px; font-weight:600;
      margin:0; letter-spacing:-.01em; }}
.sub {{ color:var(--muted); font-size:13.5px; margin:-6px 0 0; max-width:70ch; }}
.band {{ background:var(--surface); border:1px solid var(--line); border-left:3px solid var(--accent);
         border-radius:10px; padding:4px 0; box-shadow:var(--shadow); }}
.act {{ display:grid; grid-template-columns:88px minmax(180px,1.4fr) auto minmax(120px,.8fr) 96px;
        gap:12px; align-items:baseline; padding:10px 18px; border-top:1px solid var(--line-soft);
        font-size:13.5px; }}
.act:first-child {{ border-top:0; }}
.act .cat {{ font-size:11px; letter-spacing:.1em; text-transform:uppercase; color:var(--muted);
             font-family:ui-monospace,Menlo,monospace; }}
.act .id {{ font-family:ui-monospace,Menlo,monospace; font-size:12.5px; word-break:break-all; }}
.act .jump {{ font-family:ui-monospace,Menlo,monospace; font-size:12.5px; color:var(--ink-2);
              white-space:nowrap; }}
.act .jump b {{ color:var(--ink); font-weight:600; }}
.act .have {{ font-family:ui-monospace,Menlo,monospace; font-size:12.5px; color:var(--muted); }}
.arrow {{ color:var(--muted); padding:0 3px; }}
.pill {{ display:inline-block; font-size:11px; font-weight:650; letter-spacing:.04em;
         padding:2px 8px; border-radius:20px; white-space:nowrap;
         font-family:ui-monospace,Menlo,monospace; }}
.pill.verified {{ background:var(--ok-bg); color:var(--ok); }}
.pill.stale {{ background:var(--warn-bg); color:var(--warn); }}
.pill.none {{ background:var(--gap-bg); color:var(--gap); }}
.tag {{ display:inline-block; font-size:10.5px; letter-spacing:.05em; padding:1px 6px;
        border-radius:4px; border:1px solid var(--line); color:var(--muted);
        font-family:ui-monospace,Menlo,monospace; margin-left:5px; white-space:nowrap; }}
.tag.hot {{ border-color:var(--accent); color:var(--accent); background:var(--accent-soft); }}
.controls {{ position:sticky; top:0; z-index:5; background:var(--bg); padding:12px 0;
             border-bottom:1px solid var(--line); display:flex; flex-wrap:wrap; gap:10px;
             align-items:center; }}
input[type=search] {{ flex:1 1 240px; min-width:200px; padding:8px 12px; font-size:14px;
  font-family:ui-monospace,Menlo,monospace; color:var(--ink); background:var(--surface);
  border:1px solid var(--line); border-radius:7px; }}
input[type=search]::placeholder {{ color:var(--muted); }}
.chips {{ display:flex; flex-wrap:wrap; gap:6px; }}
.chip {{ font:inherit; font-size:12.5px; padding:6px 12px; border-radius:20px; cursor:pointer;
  background:var(--surface); color:var(--ink-2); border:1px solid var(--line);
  font-family:ui-monospace,Menlo,monospace; letter-spacing:.02em; }}
.chip[aria-pressed="true"] {{ background:var(--accent); border-color:var(--accent);
  color:var(--on-accent); }}
.chip:focus-visible, input:focus-visible {{ outline:2px solid var(--accent); outline-offset:2px; }}
.count {{ font-size:12.5px; color:var(--muted); font-family:ui-monospace,Menlo,monospace;
          margin-left:auto; }}
.tablewrap {{ overflow-x:auto; border:1px solid var(--line); border-radius:10px;
              background:var(--surface); box-shadow:var(--shadow); }}
table {{ width:100%; border-collapse:collapse; font-size:13.5px; }}
th {{ text-align:left; font-size:11px; letter-spacing:.11em; text-transform:uppercase;
      color:var(--muted); font-weight:600; padding:11px 14px; white-space:nowrap;
      border-bottom:1px solid var(--line); background:var(--surface-2);
      font-family:ui-monospace,Menlo,monospace; }}
td {{ padding:10px 14px; border-top:1px solid var(--line-soft); vertical-align:top; }}
tbody tr:first-child td {{ border-top:0; }}
td.id {{ font-family:ui-monospace,Menlo,monospace; font-size:12.5px; word-break:break-all;
         min-width:200px; }}
td .name {{ font-family:system-ui,sans-serif; color:var(--muted); font-size:12px;
               display:block; margin-top:2px; }}
td.ver {{ font-family:ui-monospace,Menlo,monospace; font-variant-numeric:tabular-nums;
          white-space:nowrap; }}
td.cat {{ font-family:ui-monospace,Menlo,monospace; font-size:11.5px; text-transform:uppercase;
          letter-spacing:.08em; color:var(--muted); white-space:nowrap; }}
tbody tr:hover td {{ background:var(--surface-2); }}
a.applink {{ color:inherit; text-decoration:none; border-bottom:1px dotted var(--muted); }}
a.rep {{ color:inherit; text-decoration:underline; text-decoration-color:var(--line);
         text-underline-offset:3px; }}
a.rep:hover {{ color:var(--accent); text-decoration-color:var(--accent); }}
a.applink:hover {{ color:var(--accent); border-bottom-color:var(--accent); }}
.pill.mixed {{ background:var(--accent-soft); color:var(--accent); }}
.pill:not(.verified):not(.stale):not(.none):not(.mixed) {{ background:var(--surface-2); color:var(--ink-2); }}
.empty {{ padding:34px; text-align:center; color:var(--muted); }}
.notes {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(300px,1fr)); gap:18px; }}
.note {{ background:var(--surface); border:1px solid var(--line); border-radius:10px;
         padding:18px 20px; box-shadow:var(--shadow); }}
.note h3 {{ margin:0 0 4px; font-size:14px; font-weight:650; }}
.note p {{ margin:0 0 12px; font-size:13px; color:var(--muted); }}
.note table {{ font-size:12px; }}
.note td {{ padding:5px 8px 5px 0; }}
.note ul {{ margin:0; padding:0; list-style:none; columns:2; column-gap:22px; font-size:12px; }}
.note li {{ break-inside:avoid; padding:2px 0; }}
.note .dim {{ color:var(--muted); font-size:10.5px; text-transform:uppercase; letter-spacing:.07em; }}
footer {{ border-top:1px solid var(--line); padding-top:18px; color:var(--muted); font-size:12.5px; }}
@media (max-width:720px) {{ .act {{ grid-template-columns:1fr; gap:3px; padding:12px 16px; }}
  .note ul {{ columns:1; }} }}
@media (prefers-reduced-motion:reduce) {{ * {{ transition:none !important; animation:none !important; }} }}
</style>

<div class="wrap">
  <header class="masthead">
    <div class="eyebrow">walletScrutinyCom &middot; {branch} &middot; {source}</div>
    <h1>Verification Coverage Board</h1>
    <p class="lede">Every wallet at <b>verdict: sourceavailable</b> with <b>meta: ok</b> &mdash;
      {total} entries &mdash; matched against {nostr_note}, by every verifier.
      <b>{tot_b}</b> of them have a newer upstream version than their WalletScrutiny page.</p>
  </header>

  <div class="strip" id="strip"></div>

  <section>
    <h2>Newer than our page, not yet verified</h2>
    <p class="sub">A newer version than on the WalletScrutiny page is out, and nobody has
      verified it yet. The version on the left is the one on our page.</p>
    <div class="band" id="band"></div>
  </section>

  <section id="regressions">
    <h2>Reproducibility regressions</h2>
    <p class="sub">An older version was verified <b>reproducible</b> (by any verifier) and a later
      version has only <b>not_reproducible</b> or <b>ftbfs</b> verdicts. Read from every verification
      event on Nostr, per app, variant and (desktop) artifact type. <b>{n_reg_open}</b> still open.</p>
    <div class="tablewrap">
      <table>
        <thead><tr><th>Platform</th><th>App</th><th>Last reproducible</th><th>Failed after it</th></tr></thead>
        <tbody>{reg_open}</tbody>
      </table>
    </div>
    <details>
      <summary>Recovered &mdash; {n_reg_rec} lines that failed and later reproduced again</summary>
      <div class="tablewrap">
        <table>
          <thead><tr><th>Platform</th><th>App</th><th>Newest reproducible</th><th>Failed in between</th></tr></thead>
          <tbody>{reg_rec}</tbody>
        </table>
      </div>
    </details>
  </section>

  <section>
    <h2>All entries</h2>
    <div class="controls">
      <input type="search" id="q" placeholder="Search app ID or name&hellip;" aria-label="Search apps">
      <div class="chips" id="catchips"></div>
      <div class="chips" id="statuschips"></div>
      <span class="count" id="count"></span>
    </div>
    <div class="tablewrap">
      <table>
        <thead><tr><th>Platform</th><th>App</th><th>Current</th><th>Latest verified</th>
          <th>Nostr</th><th>Status</th><th>Result date</th></tr></thead>
        <tbody id="tbody"></tbody>
      </table>
      <div class="empty" id="empty" hidden>No entries match those filters.</div>
    </div>
  </section>

  <section id="allvers">
    <h2>All verifications</h2>
    <p class="sub">Every WalletScrutiny verification event on Nostr &mdash; {n_vers} in all, by every
      verifier (ours, ABS, keraliss, samebytes and others), every platform and verdict, newest first.
      Not limited to the entries above. Click an app ID in the table above to filter this list to it.</p>
    <div class="controls">
      <input type="search" id="vq" placeholder="Search app ID or version&hellip;" aria-label="Search verifications">
      <div class="chips" id="whochips"></div>
      <div class="chips" id="vstchips"></div>
      <span class="count" id="vcount"></span>
    </div>
    <div class="tablewrap">
      <table>
        <thead><tr><th>Date</th><th>Platform</th><th>App</th><th>Version</th><th>Verdict</th>
          <th>Verifier</th></tr></thead>
        <tbody id="vbody"></tbody>
      </table>
      <div class="empty" id="vempty" hidden>No verifications match those filters.</div>
      <div class="empty" id="vmore" hidden></div>
    </div>
  </section>

  <section>
    <h2>Caveats</h2>
    <div class="notes">
      <div class="note">
        <h3>No <span class="mono">builds:</span> target</h3>
        <p>{n_nobuild} desktop/hardware entries have an empty <span class="mono">builds:</span>
          array &mdash; no build target configured yet, an earlier-stage gap than a missing verification.</p>
        <ul>{nobuild_items}</ul>
      </div>
      {lookup_note}
    </div>
  </section>

  <footer>
    Built daily by GitHub Actions from public data only: WalletScrutiny&rsquo;s app pages
    (GitLab master), upstream versions (Google Play, GitHub) and Nostr. Version comparison tolerates a
    <span class="mono">v</span> prefix and trailing <span class="mono">.0</span> components.
    Nostr verifications are kind-30301 events with an app ID, a version and a verdict of
    reproducible, not_reproducible or ftbfs (newest per verifier and target); desktop events are
    matched by their OS platform. The status is about the current version.
    For the same file (same sha256), only the newest result counts, whoever published it; "older
    results replaced" says how many no longer count, and they stay in the full list.
    <b>reproducible</b> = every verdict is reproducible; <b>mixed</b> = the files of this version
    have different verdicts; <b>failed</b> = only not_reproducible or ftbfs; <b>stale</b> = only older versions were
    verified; <b>unverified</b> = no verification at all; <b>no file to test</b> = upstream publishes
    source only, so there is nothing to compare a build with. The names under the status say who found what,
    and each one opens its report on walletscrutiny.com; [2], [3] are further results with the same
    verdict by the same verifier, such as another file or edition. Click an app ID to
    list all its results.
    "Result date" is the day (UTC) the newest of those results was published; for a stale app, the
    newest result for its latest verified version.
  </footer>
</div>

<script>
const DATA = {DATA};
const STATS = {STATS};
const VERS = {VERS};
const STATUSES = ["reproducible","mixed","failed","stale","unverified"];
const CLS = {{"reproducible":"verified","mixed":"mixed","failed":"none","stale":"stale","unverified":"unv"}};
const SEG = [["reproducible","v"],["mixed","m"],["failed","g"],["stale","s"],["none","u"]];
const SEGNAME = {{"none":"unverified"}};
const WS = "https://walletscrutiny.com/";
// link to one result's report on its wallet page; plain text when the wallet has no page
const rep = (page, id, html) => page && id
  ? `<a class="rep" href="${{WS}}${{esc(page)}}/#verificationId=${{esc(id)}}" target="_blank" rel="noopener">${{html}}</a>` : html;
const byLinks = d => d.currentBy.map(([label, ids]) => rep(d.page, ids[0], esc(label))
  + ids.slice(1, 5).map((id, i) => " " + rep(d.page, id, "[" + (i + 2) + "]")).join("")
  + (ids.length > 5 ? ` +${{ids.length - 5}} more` : "")).join(", ");
const esc = s => String(s).replace(/[&<>"]/g, c => ({{"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}})[c]);

document.getElementById("strip").innerHTML = STATS.map(s => {{
  const t = Math.max(s.n, 1), pct = x => (x / t * 100).toFixed(2) + "%";
  return `<div class="stat">
    <div class="stat-top"><span class="stat-name">${{esc(s.label)}}</span>
      <span class="stat-n">${{s.n}}</span></div>
    <div class="bar" role="img" aria-label="${{SEG.map(([k]) => s[k] + " " + (SEGNAME[k] || k)).join(", ")}}">
      ${{SEG.map(([k, c]) => `<i class="${{c}}" style="width:${{pct(s[k])}}"></i>`).join("")}}</div>
    <div class="legend">
      ${{SEG.map(([k, c]) => `<span><i class="dot ${{c}}"></i><span class="num">${{s[k]}}</span> ${{SEGNAME[k] || k}}</span>`).join("")}}</div>
    <div class="legend"><span><span class="num">${{s.bumped}}</span> newer than our page</span></div>
  </div>`;
}}).join("");

const acts = DATA.filter(d => d.bumped && !d.noFiles && ["stale","unverified"].includes(d.status))
  .sort((a, b) => a.cat.localeCompare(b.cat) || a.appId.localeCompare(b.appId));
document.getElementById("band").innerHTML = acts.length ? acts.map(d => `<div class="act">
  <span class="cat">${{esc(d.cat)}}</span>
  <span class="id">${{esc(d.appId)}}</span>
  <span class="jump">${{esc(d.bumpFrom)}}<span class="arrow">&rarr;</span><b>${{esc(d.bumpTo)}}</b></span>
  <span class="have">${{d.latest ? "have " + esc(d.latest) : "no verifications"}}</span>
  <span><span class="pill ${{CLS[d.status]}}">${{esc(d.status)}}</span></span>
</div>`).join("") : '<div class="act"><span class="have">Every newer version has a verification.</span></div>';

let q = "", cats = new Set(), sts = new Set(), bumpedOnly = false;
const catchips = document.getElementById("catchips");
const statuschips = document.getElementById("statuschips");
catchips.innerHTML = STATS.map(s =>
  `<button class="chip" type="button" aria-pressed="false" data-cat="${{s.key}}">${{esc(s.label)}}</button>`).join("");
statuschips.innerHTML = STATUSES.map(v =>
  `<button class="chip" type="button" aria-pressed="false" data-st="${{esc(v)}}">${{esc(v)}}</button>`).join("")
  + `<button class="chip" type="button" aria-pressed="false" id="bumpedonly">newer than our page</button>`;

catchips.addEventListener("click", e => {{
  const b = e.target.closest("[data-cat]"); if (!b) return;
  const k = b.dataset.cat; cats.has(k) ? cats.delete(k) : cats.add(k);
  b.setAttribute("aria-pressed", cats.has(k)); render();
}});
statuschips.addEventListener("click", e => {{
  const b = e.target.closest("button"); if (!b) return;
  if (b.id === "bumpedonly") {{ bumpedOnly = !bumpedOnly; b.setAttribute("aria-pressed", bumpedOnly); }}
  else {{ const k = b.dataset.st; sts.has(k) ? sts.delete(k) : sts.add(k);
          b.setAttribute("aria-pressed", sts.has(k)); }}
  render();
}});
document.getElementById("q").addEventListener("input", e => {{
  q = e.target.value.trim().toLowerCase(); render();
}});

const tbody = document.getElementById("tbody"), empty = document.getElementById("empty"),
      count = document.getElementById("count");
function render() {{
  const out = DATA.filter(d =>
    (!cats.size || cats.has(d.cat)) && (!sts.size || sts.has(d.status)) &&
    (!bumpedOnly || d.bumped) &&
    (!q || d.appId.toLowerCase().includes(q) || (d.title || "").toLowerCase().includes(q))
  ).sort((a, b) => a.cat.localeCompare(b.cat) || a.appId.localeCompare(b.appId));
  tbody.innerHTML = out.map(d => `<tr>
    <td class="cat">${{esc(d.cat)}}</td>
    <td class="id"><a href="#allvers" class="applink" data-app="${{esc(d.appId)}}">${{esc(d.appId)}}</a><span class="name">${{esc(d.title || "")}}</span></td>
    <td class="ver">${{esc(d.version || "—")}}${{d.bumped ? `<span class="name">our page: ${{esc(d.bumpFrom)}}</span>` : ""}}${{d.versionFrom ? `<span class="name">${{esc(d.versionFrom)}}</span>` : ""}}</td>
    <td class="ver">${{esc(d.latest || "—")}}${{d.fuzzy ? '<span class="tag">fuzzy</span>' : ""}}</td>
    <td class="ver">${{d.nNostr || "—"}}</td>
    <td><span class="pill ${{CLS[d.status]}}">${{esc(d.status)}}</span>${{d.noFiles ? '<span class="tag">no file to test</span>' : d.noBuild ? '<span class="tag">no build target</span>' : ""}}${{d.currentBy.length ? '<span class="name">' + byLinks(d) + '</span>' : ""}}${{d.nReplaced ? `<span class="name">${{d.nReplaced}} older result${{d.nReplaced > 1 ? "s" : ""}} replaced</span>` : ""}}</td>
    <td class="ver">${{rep(d.page, d.resultId, esc(d.resultDate || "—"))}}</td>
  </tr>`).join("");
  empty.hidden = out.length > 0;
  count.textContent = out.length + " of " + DATA.length;
}}
render();

// ---- All verifications ----
const vstOrder = ["reproducible","not_reproducible","ftbfs"];
const whoCount = {{}}; VERS.forEach(v => whoCount[v[5]] = (whoCount[v[5]] || 0) + 1);
const whos = Object.keys(whoCount).sort((a, b) => whoCount[b] - whoCount[a]);
const vsts = [...new Set(VERS.map(v => v[4]))].sort((a, b) =>
  ((vstOrder.indexOf(a) + 1) || 99) - ((vstOrder.indexOf(b) + 1) || 99) || a.localeCompare(b));
const VCLS = {{"reproducible":"verified","not_reproducible":"none","ftbfs":"stale"}};
let vq = "", vwho = new Set(), vst = new Set();
const whochips = document.getElementById("whochips"), vstchips = document.getElementById("vstchips");
whochips.innerHTML = whos.map(w =>
  `<button class="chip" type="button" aria-pressed="false" data-who="${{esc(w)}}">${{esc(w)}} ${{whoCount[w]}}</button>`).join("");
vstchips.innerHTML = vsts.map(s =>
  `<button class="chip" type="button" aria-pressed="false" data-vst="${{esc(s)}}">${{esc(s)}}</button>`).join("");
whochips.addEventListener("click", e => {{
  const b = e.target.closest("[data-who]"); if (!b) return;
  const k = b.dataset.who; vwho.has(k) ? vwho.delete(k) : vwho.add(k);
  b.setAttribute("aria-pressed", vwho.has(k)); vrender();
}});
vstchips.addEventListener("click", e => {{
  const b = e.target.closest("[data-vst]"); if (!b) return;
  const k = b.dataset.vst; vst.has(k) ? vst.delete(k) : vst.add(k);
  b.setAttribute("aria-pressed", vst.has(k)); vrender();
}});
const vqi = document.getElementById("vq");
vqi.addEventListener("input", e => {{ vq = e.target.value.trim().toLowerCase(); vrender(); }});
tbody.addEventListener("click", e => {{
  const a = e.target.closest(".applink"); if (!a) return;
  vqi.value = a.dataset.app; vq = a.dataset.app.toLowerCase(); vrender();
}});
const vbody = document.getElementById("vbody"), vempty = document.getElementById("vempty"),
      vmore = document.getElementById("vmore"), vcount = document.getElementById("vcount");
const VLIMIT = 400;
function vrender() {{
  const out = VERS.filter(v =>
    (!vwho.size || vwho.has(v[5])) && (!vst.size || vst.has(v[4])) &&
    (!vq || v[2].toLowerCase().includes(vq) || v[3].toLowerCase().includes(vq)));
  vbody.innerHTML = out.slice(0, VLIMIT).map(v => `<tr>
    <td class="ver">${{esc(v[0])}}</td>
    <td class="cat">${{esc(v[1] || "—")}}</td>
    <td class="id">${{esc(v[2])}}</td>
    <td class="ver">${{esc(v[3])}}</td>
    <td>${{rep(v[8], v[7], `<span class="pill ${{VCLS[v[4]] || ""}}">${{esc(v[4] || "—")}}</span>`)}}</td>
    <td class="id" title="${{esc(v[6])}}">${{esc(v[5])}}</td>
  </tr>`).join("");
  vempty.hidden = out.length > 0;
  vmore.hidden = out.length <= VLIMIT;
  vmore.textContent = `Showing the newest ${{VLIMIT}} of ${{out.length}} — search or filter to narrow.`;
  vcount.textContent = out.length + " of " + VERS.length;
}}
vrender();
</script>
</html>
"""


# ----------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description="Generate the Verification Coverage Board.")
    ap.add_argument("--repo", required=True, help="WS app data (_mobile/_desktop/_hardware)")
    ap.add_argument("--reports", default=None, help="optional local report tree (not used by the daily run)")
    ap.add_argument("--out", required=True)
    ap.add_argument("--nostr", required=True, help="kind30301.jsonl from fetch_nostr.py")
    ap.add_argument("--no-nostr", action="store_true", help="reports on disk only (not the normal run)")
    ap.add_argument("--versions", help="versions/YYYY-MM-DD.json from board_versions.py (standalone mode: "
                    "current version = upstream latest, bumped = newer than the WS page; "
                    "use with --repo cache/ws-data)")
    args = ap.parse_args()

    repo = Path(args.repo).expanduser()
    reports = Path(args.reports).expanduser() if args.reports else None
    outdir = Path(args.out).expanduser()
    outdir.mkdir(parents=True, exist_ok=True)
    if not repo.is_dir():
        sys.exit(f"repo not found: {repo}")

    branch = subprocess.run(["git", "-C", str(repo), "branch", "--show-current"],
                            capture_output=True, text=True).stdout.strip() or "detached"

    index, ignored = build_report_index(reports)
    nostr_idx, nostr_all, nostr_ver, nostr_flat = {}, 0, 0, []
    if not args.no_nostr:
        if not Path(args.nostr).expanduser().is_file():
            sys.exit(f"Nostr backup not found: {args.nostr}\nRun backup_nostr_verifications.py first "
                     "(or --no-nostr for a reports-only board).")
        load_profiles(Path(args.nostr).expanduser().with_name("profiles.json"))
        nostr_idx, nostr_all, nostr_ver, nostr_flat = load_nostr(Path(args.nostr).expanduser())
        nostr_age = Path(args.nostr).expanduser().stat().st_mtime
    rows = collect_rows(repo)
    pages = wallet_pages(repo)
    lookup_failed, source = [], "refresh.sh -g"
    if args.versions:
        # standalone mode (2026-11-14): versions come from board_versions.py, not refresh.sh
        vdata = json.loads(Path(args.versions).expanduser().read_text())
        latest = {(a["cat"], a["file"]): a for a in vdata["apps"]}
        branch = f"origin/master {vdata['ws_commit'][:10]}"
        source = f"board_versions.py {vdata['generated'][:16].replace('T', ' ')}"
        bumped = {}
        for r in rows:
            a = latest.get((r["cat"], r["file"]))
            if not a:
                continue
            r["noFiles"] = bool(a.get("no_files"))
            if a["error"]:
                lookup_failed.append(dict(r, error=a["error"]))
            if a["differs"]:
                bumped[(r["cat"], r["file"])] = ([r["version"] or "-"], [a["latest"]])
                r["version"] = a["latest"]
    else:
        bumped = git_version_bumps(repo)

    for r in rows:
        dirs, vers, fuzzy = find_reports(index, r["cat"], r["appId"])
        r.update(reportDirs=dirs, reportVersions=vers, fuzzy=fuzzy)
        nv = norm_ver(r["version"])
        evs = nostr_idx.get((r["cat"], slug(r["appId"])), [])
        nvers = sorted({e["version"] for e in evs}, key=ver_key)
        allv = sorted(set(vers) | set(nvers), key=ver_key)
        # hardware events append the device variant: "9.27.1 - BTC", "26.08.0 - m5stickv",
        # also without spaces: "7.14.3-BTC only", "3.21.0-Universal" (2026-12-18)
        base = lambda v: split_variant(v)[0]
        at = lambda v: [e for e in evs if v and norm_ver(base(e["version"])) == v]
        cur = at(nv)
        newest = newest_release(nvers)
        r["versionFrom"] = ""
        if not cur and nvers:
            # our page can name one edition ("4.21.0-btc"); the verifications use the plain version
            plain = norm_ver(split_variant(r["version"])[0])
            if plain != nv and at(plain):
                r["version"], cur = split_variant(r["version"])[0], at(plain)
            # no usable version ("VARY", blank), or older than one already verified: the lookup
            # is behind (Schildbach 10.25 after it left Google Play), so use the verified version
            elif not re.match(r"v?\d", r["version"]) or ver_key(newest)[0] > ver_key(r["version"])[0]:
                r["version"], cur = newest, at(norm_ver(newest))
                r["versionFrom"] = "from verifications"
        cur, replaced = current_results(cur)
        r["nReplaced"] = len(replaced)
        # date of the newest result behind the status; for a stale app, of its newest verified version
        dated = cur or at(norm_ver(newest)) or evs
        newest_result = max(dated, key=lambda e: e["created_at"]) if dated else None
        r["resultDate"] = (datetime.datetime.fromtimestamp(newest_result["created_at"],
                                                           datetime.timezone.utc).strftime("%Y-%m-%d")
                           if newest_result else "")
        r["resultId"] = newest_result["id"] if newest_result else ""
        r["page"] = pages.get((r["cat"], slug(r["appId"])), "")
        # "verdict (verifier, edition)" -> report ids, newest first
        by = {}
        for e in sorted(cur, key=lambda e: -e["created_at"]):
            edition = split_variant(e["version"])[1]
            by.setdefault(f"{e['status']} ({e['who']}{', ' + edition if edition else ''})", []).append(e["id"])
        have_report = bool(nv and any(norm_ver(v) == nv for v in vers))
        r.update(nostrVersions=nvers, allVersions=allv, latest=newest, nNostr=len(evs),
                 currentBy=sorted(by.items())
                           + ([("report on disk", [])] if have_report else []))
        r["status"] = ("unverified" if not allv
                       else verdict_status(cur) if cur
                       else "verified" if have_report
                       else "stale")
        b = bumped.get((r["cat"], r["file"])) if args.versions else bumped.get(r["file"])
        r["bumped"] = bool(b)
        r["bumpFrom"] = ", ".join(b[0]) if b else ""
        r["bumpTo"] = ", ".join(b[1]) if b else ""

    stats = []
    for key, label in CATS:
        sub = [r for r in rows if r["cat"] == key]
        c = Counter(r["status"] for r in sub)
        stats.append(dict(key=key, label=label, n=len(sub), reproducible=c["reproducible"],
                          mixed=c["mixed"], failed=c["failed"],
                          stale=c["stale"], none=c["unverified"],
                          bumped=sum(1 for r in sub if r["bumped"])))

    fuzzy_notes = [r for r in rows if r["fuzzy"]]
    nobuild = [r for r in rows if r["cat"] in ("desktop", "hardware") and r["builds"] == 0]

    (outdir / "rows.json").write_text(json.dumps(rows, indent=1))
    page = outdir / "verification-coverage-board.html"
    nostr_note = ("reports on disk only (--no-nostr)" if args.no_nostr else
                  f"{nostr_ver} WalletScrutiny verification events on Nostr (fetched "
                  f"{datetime.datetime.fromtimestamp(nostr_age).strftime('%Y-%m-%d %H:%M')})")
    regs = [] if args.no_nostr else find_regressions(Path(args.nostr).expanduser())
    page.write_text(render_html(rows, stats, fuzzy_notes, nobuild, branch, nostr_note, nostr_flat, regs,
                                source=source, lookup_failed=lookup_failed, pages=pages),
                    encoding="utf-8")

    # ---- console summary ----
    print(f"branch: {branch}   rows: {len(rows)}")
    if not args.no_nostr:
        print(f"nostr: {nostr_all} kind-30301 events fetched, {nostr_ver} WS verifications counted")
    for s in stats:
        print(f"  {s['label']:9s} n={s['n']:4d}  reproducible={s['reproducible']:3d} "
              f"mixed={s['mixed']:3d} failed={s['failed']:3d} "
              f"stale={s['stale']:4d} none={s['none']:4d}  newer={s['bumped']}")

    open_regs = [r for r in regs if r["open"]]
    if regs:
        print(f"\nREPRODUCIBILITY REGRESSIONS: {len(open_regs)} open, {len(regs) - len(open_regs)} recovered")
        for r in open_regs:
            print(f"  {r['cat']:8s} {r['appId']:40s} last repro {r['lastGood']['version']} -> "
                  f"failed {', '.join(f['version'] for f in r['failed'])}")

    acts = sorted([r for r in rows if r["bumped"] and not r.get("noFiles")
                   and r["status"] in ("stale", "unverified")],
                  key=lambda x: (x["cat"], x["appId"]))
    print(f"\nNEWER THAN THE WS PAGE & NOT VERIFIED ({len(acts)}):")
    for r in acts:
        have = r["allVersions"][-1] if r["allVersions"] else "-"
        print(f"  {r['cat']:8s} {r['appId']:42s} {r['bumpFrom']} -> {r['bumpTo']}  (have {have})")

    if fuzzy_notes:
        print(f"\nFUZZY MATCHES ({len(fuzzy_notes)}) - confirm before trusting:")
        for r in fuzzy_notes:
            print(f"  {r['cat']:8s} {r['appId']:38s} -> {', '.join(r['reportDirs'])}")
    if lookup_failed:
        print(f"\nVERSION LOOKUP FAILED ({len(lookup_failed)}) - board uses the WS page version:")
        for r in sorted(lookup_failed, key=lambda x: (x["cat"], x["appId"])):
            print(f"  {r['cat']:8s} {r['appId']:42s} {r['error']}")
    if ignored:
        print(f"\nNon-version report subdirs ignored: {len(ignored)}")

    print(f"\nwrote {page}")


if __name__ == "__main__":
    main()
