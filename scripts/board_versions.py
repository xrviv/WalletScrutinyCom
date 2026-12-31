#!/usr/bin/env python3
"""board_versions.py — latest upstream version of every app on the Verification Coverage Board.

Standalone replacement for running walletScrutinyCom's refresh.sh before a board update
(2026-11-14). It runs no WalletScrutiny code and never writes to the WS repo:

  1. WS app data, read-only: `git fetch origin master` in the WS repo, then `git archive` of
     _mobile/_desktop/_hardware into cache/ws-data/ (working tree, branch, stash untouched).
  2. The board's apps: same selection as verification_board.collect_rows()
     (verdict: sourceavailable, meta ok/empty/none; Android, Desktop, Hardware).
  3. Latest versions: Android from Google Play (google-play-scraper); Desktop and Hardware from
     GitHub (token from $GITHUB_TOKEN or `gh auth token`, never on a command line), using the
     per-app rules in version_rules.yaml.
  4. Writes versions/YYYY-MM-DD.json. A failed lookup is recorded, never fatal; the board then
     uses the WS page version for that app.

Usage:  python3 board_versions.py --repo <WS checkout> --cache <dir> --out <dir> [--workers 8]
"""
import argparse
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests
import yaml
from google_play_scraper.constants.regex import Regex
from google_play_scraper.constants.request import Formats
from google_play_scraper.utils.request import get as play_get

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from verification_board import collect_rows, front_matter, norm_ver  # noqa: E402

GITHUB = "https://api.github.com"
PRE = re.compile(r"^[-.]?(a|b|rc|alpha|beta|pre|dev)\d*$", re.I)


# ----------------------------------------------------------------- WS data (read-only)
def ws_snapshot(repo, dest):
    """Copy _mobile/_desktop/_hardware from origin/master into dest; return the commit."""
    git = ["git", "-C", str(repo)]
    subprocess.run(git + ["fetch", "--quiet", "origin", "master"], check=True)
    sha = subprocess.run(git + ["rev-parse", "FETCH_HEAD"], check=True,
                         capture_output=True, text=True).stdout.strip()
    stamp = dest / ".commit"
    if stamp.is_file() and stamp.read_text().strip() == sha:
        return sha
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    archive = subprocess.Popen(git + ["archive", sha, "_mobile", "_desktop", "_hardware"],
                               stdout=subprocess.PIPE)
    subprocess.run(["tar", "-x", "-C", str(dest)], stdin=archive.stdout, check=True)
    if archive.wait() != 0:
        sys.exit("git archive failed")
    stamp.write_text(sha + "\n")
    return sha


# ----------------------------------------------------------------- versions
def clean(v):
    """WS normalisation: keep the part after the last '/', drop a leading v."""
    v = str(v or "").strip()
    return re.sub(r"^v", "", v.rsplit("/", 1)[-1], flags=re.I)


def sort_key(v):
    m = re.match(r"^v?(\d+(?:\.\d+)*)(.*)$", v)
    if not m:
        return ((), 0, v)
    nums = tuple(int(x) for x in m.group(1).split("."))
    nums += (0,) * (6 - len(nums))
    suffix = m.group(2)
    return (nums, 0 if suffix and PRE.match(suffix) else 1, suffix)


def looks_like_version(v):
    return bool(re.match(r"^v?\d+(\.\d+)+", v))


# ----------------------------------------------------------------- GitHub
class GitHub:
    def __init__(self, token):
        self.s = requests.Session()
        self.s.headers.update({"Accept": "application/vnd.github+json",
                               "User-Agent": "verification-board"})
        if token:
            self.s.headers["Authorization"] = f"Bearer {token}"

    def get(self, endpoint, **params):
        for attempt in range(3):
            r = self.s.get(GITHUB + endpoint, params=params, timeout=30)
            if r.status_code == 403 and "rate limit" in r.text.lower() and attempt < 2:
                time.sleep(5)
                continue
            return r
        return r

    def paged(self, path, pages=10):
        out = []
        for page in range(1, pages + 1):
            r = self.get(path, per_page=100, page=page)
            if r.status_code != 200:
                raise RuntimeError(f"HTTP {r.status_code} on {path}")
            batch = r.json()
            out += batch
            if len(batch) < 100:
                break
        return out


def repo_path(url):
    m = re.search(r"github\.com[/:]([^/\s]+)/([^/\s#?]+)", str(url or ""))
    return f"{m.group(1)}/{m.group(2).removesuffix('.git')}" if m else None


def newest(cands):
    """cands: {version: when}; return (version, when) of the highest version."""
    if not cands:
        raise RuntimeError("no matching versions")
    v = max(cands, key=sort_key)
    return v, cands[v]


def has_no_files(gh, repo, version):
    """True if the GitHub release of this version has no uploaded files, or there is no release."""
    for tag in dict.fromkeys((f"v{version.removeprefix('v')}", version.removeprefix("v"))):
        r = gh.get(f"/repos/{repo}/releases/tags/{tag}")
        if r.status_code == 200:
            return not r.json().get("assets")
        if r.status_code != 404:
            raise RuntimeError(f"HTTP {r.status_code} on releases/tags/{tag}")
    return True


def gh_latest(gh, row, rule):
    """Return (version, source url, when). `when` says how to date the release, looked up only
    if needed: ("date", "YYYY-MM-DD") | ("commit", repo, sha) | ("path", repo, file path)."""
    kind = rule.get("kind", "release_latest")
    repo = rule.get("repo") or repo_path(row["repo"])
    if not repo and kind != "trezor":
        raise RuntimeError(f"no GitHub repository ({row['repo'] or 'none'})")

    def tag_versions(pages, keep):
        out = {}
        for t in gh.paged(f"/repos/{repo}/tags", pages=pages):
            v = keep(t["name"])
            if v:
                out.setdefault(v, ("commit", repo, t["commit"]["sha"]))
        return out

    if kind == "release_latest":
        r = gh.get(f"/repos/{repo}/releases/latest")
        if r.status_code == 200:
            j = r.json()
            return (clean(j["tag_name"]), f"https://github.com/{repo}/releases/latest",
                    ("date", (j.get("published_at") or "")[:10]))
        if r.status_code != 404:
            raise RuntimeError(f"HTTP {r.status_code} on releases/latest")
        # no releases: the first tag GitHub lists, as WS's fetchLatestTag does. Not the highest
        # version: pitrezor's fork lists python/v0.11.5 first (the page's version) but also
        # carries upstream core/v2.x tags.
        r = gh.get(f"/repos/{repo}/tags", per_page=100)
        if r.status_code != 200 or not r.json():
            raise RuntimeError("no releases or tags")
        t = r.json()[0]
        return (clean(t["name"]), f"https://github.com/{repo}/tags",
                ("commit", repo, t["commit"]["sha"]))

    if kind == "tags":
        def keep(name):
            if rule.get("prefix"):
                if not name.startswith(rule["prefix"]):
                    return None
                name = name[len(rule["prefix"]):]
            if rule.get("extract"):
                m = re.search(rule["extract"], name)
                if not m:
                    return None
                name = m.group(1)
            if rule.get("regex") and not re.fullmatch(rule["regex"], name):
                return None
            return name
        v, when = newest(tag_versions(10, keep))
        return clean(v), f"https://github.com/{repo}/tags", when

    if kind == "releases":
        p = rule["name_prefix"]
        cands = {}
        for x in gh.paged(f"/repos/{repo}/releases", pages=3):
            if (x.get("name") or "").startswith(p):
                cands.setdefault(x["name"][len(p):], ("date", (x.get("published_at") or "")[:10]))
        v, when = newest(cands)
        return clean(v), f"https://github.com/{repo}/releases", when

    if kind == "trezor":
        model = rule["model"]
        r = gh.get(f"/repos/trezor/data/contents/firmware/{model}", ref="master")
        if r.status_code != 200:
            raise RuntimeError(f"HTTP {r.status_code} on trezor/data firmware/{model}")
        cands = {}
        for f in r.json():
            n = f.get("name", "")
            m = re.search(r"(\d+\.\d+\.\d+)", n)
            if n.endswith(".bin") and model in n and m:
                cands.setdefault(m.group(1), ("path", "trezor/data", f"firmware/{model}/{n}"))
        v, when = newest(cands)
        return v, f"https://github.com/trezor/data/tree/master/firmware/{model}", when

    raise RuntimeError(f"unknown rule kind {kind}")


def gh_date(gh, when):
    """Release date (YYYY-MM-DD) for a `when` from gh_latest, or "" if unknown."""
    try:
        if when[0] == "date":
            return when[1]
        if when[0] == "commit":
            r = gh.get(f"/repos/{when[1]}/commits/{when[2]}")
            return r.json()["commit"]["committer"]["date"][:10] if r.status_code == 200 else ""
        if when[0] == "path":
            r = gh.get(f"/repos/{when[1]}/commits", path=when[2], per_page=1)
            return r.json()[0]["commit"]["author"]["date"][:10] if r.status_code == 200 and r.json() else ""
    except (KeyError, IndexError, ValueError):
        return ""
    return ""


# ----------------------------------------------------------------- Google Play
# The package's own app() reads only the first path and reports "Varies with device" for apps
# whose version sits under the fallback path; the Node package WS uses tries both (2026-11-14:
# cash.p.terminal, onl.coconut.wallet). So we fetch the page and read both paths ourselves.
PLAY_PATHS = ([1, 2, 140, 0, 0, 0], [1, 2, -1, "141", 0, 0, 0])


def dig(obj, path):
    try:
        for p in path:
            obj = obj[p]
        return obj
    except (KeyError, IndexError, TypeError):
        return None


def play_version(app_id, country):
    dom = play_get(Formats.Detail.build(app_id=app_id, lang="en", country=country))
    data = {}
    for m in Regex.SCRIPT.findall(dom):
        k, v = Regex.KEY.findall(m), Regex.VALUE.findall(m)
        if k and v:
            data[k[0]] = json.loads(v[0])
    for path in PLAY_PATHS:
        v = dig(data.get("ds:5"), path)
        if isinstance(v, str) and v:
            return v
    return None


def play_latest(app_id, country):
    last = None
    for attempt in range(3):
        try:
            v = play_version(app_id, country)
            if not v or not looks_like_version(str(v)):
                raise RuntimeError(f"Play shows no usable version ({v!r})")
            return str(v), f"https://play.google.com/store/apps/details?id={app_id}"
        except Exception as e:  # noqa: BLE001 - library raises several types
            last = e
            if "not found" in str(e).lower():
                break
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"Google Play: {last}")


# ----------------------------------------------------------------- main
def github_token():
    if os.environ.get("GITHUB_TOKEN"):
        return os.environ["GITHUB_TOKEN"]
    r = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True)
    return r.stdout.strip() or None


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--repo", required=True, help="WalletScrutiny checkout (origin = GitLab)")
    ap.add_argument("--cache", required=True, help="where _mobile/_desktop/_hardware are copied")
    ap.add_argument("--out", required=True, help="folder for versions/YYYY-MM-DD.json")
    ap.add_argument("--rules", default=str(HERE / "version_rules.yaml"))
    ap.add_argument("--workers", type=int, default=8)
    args = ap.parse_args()

    t0 = time.time()
    data = Path(args.cache).expanduser()
    sha = ws_snapshot(Path(args.repo).expanduser(), data)
    rows = collect_rows(data)
    rules = yaml.safe_load(Path(args.rules).read_text()) or {}
    print(f"WS data: origin/master {sha[:10]}   board apps: {len(rows)}")

    token = github_token()
    if not token:
        print("WARNING: no GitHub token; GitHub allows 60 requests/hour without one")
    gh = GitHub(token)

    def lookup(row):
        rec = dict(cat=row["cat"], file=row["file"], appId=row["appId"],
                   ws_version=row["version"], latest="", source="", error="")
        try:
            if row["cat"] == "android":
                blk = (front_matter(data / "_mobile" / row["file"]) or {}).get("android") or {}
                if blk.get("playStore") is False:
                    raise RuntimeError("not on Google Play (playStore: false)")
                country = blk.get("appCountry") or "us"
                rec["latest"], rec["source"] = play_latest(row["appId"], country)
            else:
                rule = (rules.get(row["cat"]) or {}).get(row["file"]) or {}
                rec["latest"], rec["source"], when = gh_latest(gh, row, rule)
                # WS rule (refresh_common.mjs): a release dated before the page's `updated:`
                # is not newer (pitrezor's fork carries upstream Trezor tags, bowser an old 0.01)
                page = front_matter(data / f"_{row['cat']}" / row["file"]) or {}
                updated = str(page.get("updated") or "")[:10]
                if updated and norm_ver(rec["latest"]) != norm_ver(rec["ws_version"]):
                    released = gh_date(gh, when)
                    if released and released < updated:
                        rec["ignored"] = f"{rec['latest']} released {released}, page updated {updated}"
                        rec["latest"] = rec["ws_version"]
                if rule.get("source_only") and rec["latest"]:
                    rec["no_files"] = has_no_files(gh, rule.get("repo") or repo_path(row["repo"]),
                                                   rec["latest"])
        except Exception as e:  # noqa: BLE001 - one app must not stop the run
            rec["error"] = str(e)[:300]
        rec["differs"] = bool(rec["latest"]) and norm_ver(rec["latest"]) != norm_ver(rec["ws_version"])
        return rec

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        recs = list(pool.map(lookup, rows))

    outdir = Path(args.out).expanduser()
    outdir.mkdir(parents=True, exist_ok=True)
    out = outdir / f"{datetime.date.today():%F}.json"
    out.write_text(json.dumps(dict(generated=datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
                                   ws_commit=sha, apps=recs), indent=1) + "\n")

    for cat in ("android", "desktop", "hardware"):
        sub = [r for r in recs if r["cat"] == cat]
        print(f"  {cat:8s} {len(sub):3d} apps  newer than WS page: {sum(r['differs'] for r in sub):3d}"
              f"  lookup failed: {sum(bool(r['error']) for r in sub)}")
    for r in sorted((r for r in recs if r["differs"]), key=lambda x: (x["cat"], x["appId"])):
        print(f"  NEW   {r['cat']:8s} {r['appId']:42s} {r['ws_version'] or '-'} -> {r['latest']}")
    for r in sorted((r for r in recs if r.get("ignored")), key=lambda x: (x["cat"], x["appId"])):
        print(f"  OLDER {r['cat']:8s} {r['appId']:42s} {r['ignored']}")
    for r in sorted((r for r in recs if r["error"]), key=lambda x: (x["cat"], x["appId"])):
        print(f"  FAIL  {r['cat']:8s} {r['appId']:42s} {r['error']}")
    print(f"wrote {out}  ({time.time() - t0:.0f}s)")


if __name__ == "__main__":
    main()
