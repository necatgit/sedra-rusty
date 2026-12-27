#!/usr/bin/env python3
"""SEDRA (#13): public status page of the Sedra testnet, built from the CSV files of sedra-testnet-monitor.

SIP-0003 section 4.4 promises "a status page with recent blocks". This script writes a static `index.html`, a
`status.json` and the page's assets (`status_assets/`: stylesheet, a small optional script, logos) into an output
directory that any web server can serve. It runs once per call (a systemd timer calls it every minute, see
systemd/sedra-testnet-status.timer); it needs only the Python standard library and never talks to a node itself, so
the page can be built next to the monitor and copied to a public web host (`--publish`).

Usage:
  python3 status_page.py MONITOR_DIR --out WWW_DIR [--activation 345600] [--finality 86400]
         [--old old-go] [--seed host:22211 ...] [--pool stratum+tcp://host:15555] [--report-url URL]
         [--software NAME=TEXT ...] [--about NAME=TEXT ...] [--start-time 2026-11-27T10:00:00Z]
         [--criteria criteria.json] [--publish user@host:/var/www/testnet/]

Shown: a TEST NETWORK banner; the phase; a plain-language "What is this?" (the text of sedra-project
testnet/EXPLAINER.md); before the first block a countdown to the announced start (`--start-time`,
a fixed time, also in the visitor's local time); countdowns to the ban start and the activation, estimated from the
DAA score and the block rate of the last 30 minutes of blocks (before the start, and in the first ten minutes after
it, the plan at one DAA per second; no estimate while the
chain does not advance, and the script stops ticking when the monitor data is old); tip DAA score, DAA
rate, difficulty and hashrate estimate; every node with its software (the operator's `--software` label, else Rust
sedra-rusty for upgraded and Go sedrad for `--old` nodes, plus the version the node reports over RPC), a one-line
role (`--about`), its state and whether it still has the reference chain;
blocks native and merged-mined (all time, last 24 h, per day, per coinbase tag); the SIP-0003 pass criteria (1, 2, 3
and 8 from the monitor's data, 4 to 7 from the operator's `--criteria` file); how to join (guide, faucet, release,
checksums, seeds, pool); "Blocks found" of the last 3 h, one row per piece of mining work (a Sedra, a ZKas and a
Kaspa testnet-10 block of the testnet pool from one share are one row, matched by the Kaspa parent; `--pool-api`
and `--pool-id` add the pool's Kaspa blocks) with filter counters; "At the pool now" (connected miners, the operator's own
test miner by worker name, `--own-worker`, apart from other miners, and a notice when merged mining is active but nobody
mines at the pool). Not shown on purpose: payout scripts (only how many distinct ones), miner addresses and worker names,
node errors (they can contain addresses) and anything about hosts beyond the seed and pool addresses given.

blocks.csv grows by about 86,400 rows a day, so it and agreement.csv are read incrementally: a small state file in the
output directory keeps the byte offsets, the counters and one-minute buckets of the last 24 h (payout scripts only as
short digests). Delete it to recount from the start.
"""
import argparse
import csv
import datetime as dt
import hashlib
import html
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
from collections import Counter, deque

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import reports  # noqa: E402  (12-hour reports, next to this file)

STATE = ".status-state.json"
ASSETS = "status_assets"
RECENT = 30
FOUND_TOP = 25  # rows of the blocks-found list under "All"
FOUND_PER_CAT = 10  # at least this many rows for every other filter
FOUND_WINDOW = 3 * 3600  # the list and its counters: the last 3 h (cut to what the tail of blocks.csv holds)
DAY = 86400
WINDOW_BOOTSTRAP_BYTES = 64_000_000  # once, for a state file from before the 24 h windows: about a day of blocks.csv
POOL_IDLE = 600  # no share at the testnet pool for this long: "no miner is mining at the pool right now"
OWN_WORKERS = ("operator", "actcheck", "testminer", "noaux", "diag")  # worker names of the operator's own test miners
# (with or without a "b" suffix; --own-worker replaces them, --own adds addresses and scripts)
KAS_EXPLORER = "https://explorer-tn10.kaspa.org/blocks/"  # Kaspa testnet-10 block explorer (public, not ours)
BLOCKS_PAGE = "blocks.html"  # the block view: details of every row the "Blocks found" list shows, and a search
HISTORY = "history"  # one JSON file per hour of rows with a Kaspa parent, for the block view's search
HISTORY_HOURS = 24
KAS_API = "https://api-tn10.kaspa.org/blocks/"  # the same block as JSON: ...?includeTransactions=true
PERF_MAX_AGE = 2 * 3600  # a miner's newest hourly performance bucket older than this is not "now"
KEEP_KEYS = 5000  # most distinct payout scripts, pool miners or peers the state keeps (digests only)
STALE_SECONDS = 300
RATE_WINDOW = 1800  # seconds of blocks the DAA rate is measured over: recent enough not to carry the start-up burst
RATE_MIN_SPAN = 600  # a rate needs at least this much of the window, otherwise the ETA stays on the plan
NOMINAL_DAA_PER_SECOND = 1  # testnet target: one block per second
TWO_WEEKS = 14 * 86400
GITHUB = "https://github.com/necatgit"
DEFAULTS = {
    "guide_url": f"{GITHUB}/sedra-project/blob/main/testnet/GUIDE.md",
    "faucet_url": f"{GITHUB}/sedra-project/issues/new?template=testnet-report.md",
    "release_url": f"{GITHUB}/sedra-rusty/releases/tag/sedra-v0.2.0-testnet.1",
    "checksums_url": f"{GITHUB}/sedra-project/blob/main/release/v0.2.0-testnet.1-SHA256SUMS",
    "sip_url": f"{GITHUB}/sedra-project/blob/main/proposals/SIP-0003-public-testnet.md",
    "explainer_url": f"{GITHUB}/sedra-project/blob/main/testnet/EXPLAINER.md",
    "home_url": "https://puddlepool.com",
}
CRITERIA = [
    (1, "Activation at the announced DAA score without a split; the self-parent ban starts 2 × finality depth earlier"),
    (2, "Merged-mined and natively mined blocks side by side, accepted by every upgraded node"),
    (3, "Old nodes follow before activation and stop at the first merged-mined block"),
    (4, "A node started from scratch after activation syncs, including the pruning proof with merged-mined headers"),
    (5, "A pool pays both coins (Kaspa testnet and Sedra testnet) and per-miner addresses work"),
    (6, "The Go sedrawallet sends and receives"),
    (7, "At least one participant outside this project runs a node or mines and reports"),
    (8, "At least two weeks after activation without a consensus failure"),
    (9, "Proposed addition: one Kaspa testnet-10 parent carries both a ZKas and a Sedra commitment; both chains accept, "
        "no block rejected because of the other tag, no double credit"),
]
# state of a criterion -> label shown and CSS class
STATES = {
    "waiting": ("waiting", "wait"),
    "running": ("in progress", "run"),
    "met": ("met so far", "ok"),
    "passed": ("passed", "ok"),
    "failed": ("failed", "bad"),
    "open": ("not measured yet", "wait"),
}


def now():
    return int(dt.datetime.now(dt.timezone.utc).timestamp())


def utc(t):
    return dt.datetime.fromtimestamp(int(t), dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def utc_s(t):
    return dt.datetime.fromtimestamp(int(t), dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def span(seconds):
    """A duration as '2 d 4 h', '3 h 12 min' or '45 s'."""
    s = max(0, int(seconds))
    d, h, m = s // 86400, s % 86400 // 3600, s % 3600 // 60
    if d:
        return f"{d} d {h} h"
    if h:
        return f"{h} h {m} min"
    if m:
        return f"{m} min"
    return f"{s} s"


def si(v, unit=""):
    """1234567 -> '1.23 M' (+ unit)."""
    if v is None:
        return "-"
    for p, n in ((1e15, "P"), (1e12, "T"), (1e9, "G"), (1e6, "M"), (1e3, "k")):
        if abs(v) >= p:
            return f"{v / p:.2f} {n}{unit}"
    return f"{v:.0f} {unit}".rstrip() if unit else f"{v:.0f}"


def tag(extra):
    # the node writes "<version>/<miner extra data>"; the pool or miner tag is what follows the first slash
    return extra.split("/", 1)[1] if "/" in extra else extra


def tail_rows(path, max_bytes=2_000_000):
    """The last rows of a CSV file (the header is read separately), without reading the whole file."""
    if not os.path.exists(path):
        return []
    with open(path, "rb") as f:
        header = f.readline().decode()
        size = os.fstat(f.fileno()).st_size
        start = max(f.tell(), size - max_bytes)
        f.seek(start)
        data = f.read().decode(errors="replace")
    if start > len(header):
        data = data.split("\n", 1)[1] if "\n" in data else ""  # drop the partial first line
    return list(csv.DictReader(io.StringIO(header + data)))


def fresh_state():
    return {"offset": 0, "header": None, "kinds": {}, "tags": {}, "days": {}, "first_merged": None, "sdm1": [],
            "after_activation": {}, "reached": {}, "agree_offset": 0, "agree_header": None, "first_miss": {},
            "zkas_offset": 0, "zkas_header": None, "zkas_kinds": {}, "zkas_days": {},
            "shared_offset": 0, "shared_header": None, "shared_count": 0, "shared_first": None,
            "w24": {}, "zw24": {}, "w24_ready": False, "zw24_ready": False,
            "pool_valid": None, "pool_share_t": None, "pool_seen_t": None,
            "scripts": {}, "scripts_ready": False, "pool_out": {}, "pool_track_t": None,
            "peers_offset": 0, "peers_header": None, "peer_keys": {}, "peers_first_t": None}


def digest(text):
    """A short digest of an address, script or peer key: the state keeps these, never the value itself."""
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def seen_add(table, key, t):
    """First and last time of `key` in `table` ({key: [first, last, count]}), at most KEEP_KEYS keys."""
    e = table.get(key)
    if e:
        e[0], e[1], e[2] = min(e[0], t), max(e[1], t), e[2] + 1
    elif len(table) < KEEP_KEYS:
        table[key] = [t, t, 1]


def scripts_bootstrap(path, st):
    """Once, for a state file from before the payout counters: every payout script of blocks.csv up to the stored
    offset, as digests with their first and last time. The rows after the offset come through read_new as usual."""
    if st.get("scripts_ready"):
        return
    st["scripts_ready"] = True
    end = st.get("offset") or 0
    if not end or not os.path.exists(path):
        return
    with open(path, "rb") as f:
        cols = f.readline().decode().strip().split(",")
        if "payout_script" not in cols:
            return
        i, it = cols.index("payout_script"), cols.index("unix_time")
        pos = f.tell()
        for line in f:
            pos += len(line)
            if pos > end:
                break
            p = line.decode(errors="replace").rstrip("\r\n").split(",")
            if len(p) > i and p[i] and p[it].isdigit():
                seen_add(st["scripts"], digest(p[i]), int(p[it]))


def window_add(win, b, full=True):
    """Counts one block row into its one-minute bucket of a rolling 24 h window (kept in the state, so the "last 24 h"
    counts never depend on how much of the file a tail read covers). Payout scripts are kept only as short digests,
    to count distinct ones."""
    t = int(b["unix_time"])
    w = win.setdefault(str(t - t % 60), {"k": {}} | ({"t": {}, "p": []} if full else {}))
    w["k"][b["kind"]] = w["k"].get(b["kind"], 0) + 1
    if full:
        tg = tag(b.get("extra_data") or "") or "(none)"
        w["t"][tg] = w["t"].get(tg, 0) + 1
        if b.get("payout_script"):
            d = hashlib.sha256(b["payout_script"].encode()).hexdigest()[:12]
            if d not in w["p"]:
                w["p"].append(d)


def window_bootstrap(path, st, okey, wkey, t_now, full=True):
    """Fills a window once from the rows before the stored offset (a state file written before the windows existed);
    the rows after the offset come through read_new as usual, so no row is counted twice."""
    rkey = wkey + "_ready"
    if st.get(rkey):
        return
    st[rkey] = True
    end = st.get(okey) or 0
    if not end or not os.path.exists(path):
        return
    with open(path, "rb") as f:
        header = f.readline().decode()
        start = max(f.tell(), end - WINDOW_BOOTSTRAP_BYTES)
        f.seek(start)
        data = f.read(end - start).decode(errors="replace")
    if start > len(header):
        data = data.split("\n", 1)[1] if "\n" in data else ""
    for b in csv.DictReader(io.StringIO(header + data)):
        if b.get("unix_time") and int(b["unix_time"]) >= t_now - DAY:
            window_add(st[wkey], b, full)


def window_prune(win, t_now):
    for k in [k for k in win if int(k) + 60 <= t_now - DAY]:
        del win[k]


def window_sum(win, t_now):
    """Kinds, tags and distinct payout digests of the buckets that overlap the last 24 h."""
    kinds, tags, pays = Counter(), Counter(), set()
    for k, w in win.items():
        if int(k) + 60 > t_now - DAY:
            kinds.update(w["k"])
            tags.update(w.get("t", {}))
            pays.update(w.get("p", []))
    return kinds, tags, len(pays)


def load_state(path):
    st = fresh_state()
    try:
        with open(path) as f:
            st.update(json.load(f))
    except (OSError, ValueError):
        pass
    return st


def read_new(path, st, okey, hkey):
    """The complete CSV rows written since the last call; keeps the byte offset in st[okey], the header in st[hkey].
    A file that shrank was replaced (reset): returns None so the caller starts over."""
    if not os.path.exists(path):
        return []
    with open(path, "rb") as f:
        size = os.fstat(f.fileno()).st_size
        if size < st[okey]:
            return None
        if st[okey] == 0:
            st[hkey] = f.readline().decode().strip()
            st[okey] = f.tell()
        f.seek(st[okey])
        data = f.read()
    end = data.rfind(b"\n") + 1  # only complete lines; the monitor may be writing the last one
    st[okey] += end
    return list(csv.DictReader(io.StringIO(st[hkey] + "\n" + data[:end].decode(errors="replace"))))


def count_blocks(path, st, a, ban_start, t_now):
    window_bootstrap(path, st, "offset", "w24", t_now)
    scripts_bootstrap(path, st)
    new = read_new(path, st, "offset", "header")
    if new is None:  # blocks.csv replaced: recount everything
        keep = {k: st[k] for k in ("agree_offset", "agree_header", "first_miss", "zkas_offset", "zkas_header",
                                   "zkas_kinds", "zkas_days", "shared_offset", "shared_header", "shared_count",
                                   "shared_first", "zw24", "zw24_ready", "pool_valid", "pool_share_t",
                                   "pool_seen_t", "pool_out", "pool_track_t", "peers_offset", "peers_header",
                                   "peer_keys", "peers_first_t")}
        st.clear()
        st.update(fresh_state() | keep | {"w24_ready": True, "scripts_ready": True})
        new = read_new(path, st, "offset", "header") or []
    for b in new:
        k = b["kind"]
        daa = int(b["daa_score"])
        st["kinds"][k] = st["kinds"].get(k, 0) + 1
        if int(b["unix_time"]) >= t_now - DAY:
            window_add(st["w24"], b)
        if b.get("payout_script"):
            seen_add(st["scripts"], digest(b["payout_script"]), int(b["unix_time"]))
        key = f"{tag(b['extra_data']) or '(none)'}|{k}"
        st["tags"][key] = st["tags"].get(key, 0) + 1
        d = dt.datetime.fromtimestamp(int(b["unix_time"]), dt.timezone.utc).strftime("%Y-%m-%d")
        st["days"].setdefault(d, {})
        st["days"][d][k] = st["days"][d].get(k, 0) + 1
        if daa >= a.activation:
            st["after_activation"][k] = st["after_activation"].get(k, 0) + 1
        for name, target in (("ban", ban_start), ("activation", a.activation)):
            if daa >= target and name not in st["reached"]:
                st["reached"][name] = int(b["unix_time"])
        if k == "merged" and (st["first_merged"] is None or daa < st["first_merged"]["daa_score"]):
            st["first_merged"] = {"hash": b["hash"], "daa_score": daa, "unix_time": int(b["unix_time"])}
        if "SDM1" in b["extra_data"]:
            st["sdm1"] = (st["sdm1"] + [{"hash": b["hash"], "daa_score": daa}])[-20:]


def count_zkas(path, st, t_now):
    """ZKas blocks (monitor --zkas, zkas_blocks.csv): kinds and per day, read incrementally like blocks.csv."""
    window_bootstrap(path, st, "zkas_offset", "zw24", t_now, full=False)
    new = read_new(path, st, "zkas_offset", "zkas_header")
    if new is None:
        st.update(zkas_offset=0, zkas_header=None, zkas_kinds={}, zkas_days={}, zw24={}, zw24_ready=True)
        new = read_new(path, st, "zkas_offset", "zkas_header") or []
    for b in new:
        k = b["kind"]
        st["zkas_kinds"][k] = st["zkas_kinds"].get(k, 0) + 1
        if int(b["unix_time"]) >= t_now - DAY:
            window_add(st["zw24"], b, full=False)
        d = dt.datetime.fromtimestamp(int(b["unix_time"]), dt.timezone.utc).strftime("%Y-%m-%d")
        st["zkas_days"].setdefault(d, {})
        st["zkas_days"][d][k] = st["zkas_days"][d].get(k, 0) + 1


def count_shared(path, st):
    """Kaspa parents that produced both a Sedra and a ZKas block (monitor's shared_parents.csv)."""
    new = read_new(path, st, "shared_offset", "shared_header")
    if new is None:
        st.update(shared_offset=0, shared_header=None, shared_count=0, shared_first=None)
        new = read_new(path, st, "shared_offset", "shared_header") or []
    for r in new:
        st["shared_count"] += 1
        if st["shared_first"] is None:
            st["shared_first"] = {"unix_time": int(r["unix_time"]), "parent_prefix": r["parent_prefix"],
                                  "sedra_hash": r["sedra_hash"], "zkas_hash": r["zkas_hash"]}


KAS_OVERLAP = 1800  # pool blocks this much older than the newest one known are read again (status: orphaned late)
KAS_MAX_PAGES = 250  # pages of 100 per run at most: 3 h at the 2026-12-16 rate on a first run, about 26 after


def pool_parent_blocks(api, pid, since, st=None, timeout=3, max_pages=KAS_MAX_PAGES):
    """Kaspa testnet-10 blocks the testnet pool found since `since`: [{"hash", "height", "t", "status"}], from the pool
    API's block list of the parent pool (read only; no miner addresses are taken). None when the API does not answer.

    With a state `st` the blocks are kept there (st["kas_cache"]) and each run reads only the newest pages, back to
    KAS_OVERLAP before the newest block it already had, so a status that changes late (orphaned) is still picked up.
    Without it every run read at most 20 pages (2,000 entries, Sedra and ZKas aux entries included): on 2026-12-16 the
    pool found 44,159 Kaspa blocks a day, so that covered about 23 minutes of the 3 h window, and the Kaspa counts and
    the measured overlap line were too low."""
    cache = st.setdefault("kas_cache", {}) if st is not None else {}
    stop = since
    if cache:
        stop = max(since, max(b["t"] for b in cache.values()) - KAS_OVERLAP)
    try:
        for page in range(max_pages):
            url = f"{api.rstrip('/')}/api/pools/{pid}/blocks?page={page}&pageSize=100"
            with urllib.request.urlopen(url, timeout=timeout) as f:
                items = json.load(f)
            if not items:
                break
            older = False
            for b in items:
                if b.get("poolId", pid) != pid or not b.get("hash"):  # the parent's list also holds the aux blocks
                    continue
                t = int(dt.datetime.fromisoformat(b["created"].replace("Z", "+00:00")).timestamp())
                if t < stop:
                    older = True
                    continue
                cache[b["hash"].lower()] = {"hash": b["hash"].lower(), "height": int(b.get("blockHeight") or 0), "t": t,
                                            "status": str(b.get("status") or "")}
            if older:
                break
    except (OSError, ValueError, KeyError):
        return None
    for h in [h for h, b in cache.items() if b["t"] < since]:
        del cache[h]
    return sorted(cache.values(), key=lambda b: -b["t"])


def pool_activity(api, pid, own, st, t_now, timeout=3, max_miners=50, own_addresses=frozenset()):
    """Who mines at the testnet pool right now, read only from its API: connected miners, the time of the last share
    (the pool's valid-share counter, followed in the state), and the hashrate of the operator's own test miners apart
    from everyone else's. A miner is the operator's own when its address is in `own_addresses` (--own) or, without
    such a list, when its worker name is in `own`. Outside miners are kept in the state only as address digests with
    their first and last time; nothing about them is published but counts. None when the API does not answer.

    Workers come from /miners/{addr}/performance (hourly buckets, the newest is the current hour): /miners/{addr}
    itself computes far more and took 4-7 s on the testnet pool (2026-12-16), longer than the 3 s timeout, so the
    "at the pool now" line had been missing since the pool's history grew."""
    base = api.rstrip("/")
    try:
        with urllib.request.urlopen(f"{base}/metrics", timeout=timeout) as f:
            valid = reports.metric(f.read().decode(errors="replace"), "miningcore_valid_shares_total", pid) or 0
        with urllib.request.urlopen(f"{base}/api/pools/{pid}", timeout=timeout) as f:
            stats = (json.load(f).get("pool") or {}).get("poolStats") or {}
        with urllib.request.urlopen(f"{base}/api/pools/{pid}/miners?page=0&pageSize={max_miners}", timeout=timeout) as f:
            miners = [m.get("miner") for m in json.load(f) if m.get("miner")]
        own_hr, own_workers, other_hr, others = 0.0, 0, 0.0, 0
        for addr in miners:
            with urllib.request.urlopen(f"{base}/api/pools/{pid}/miners/{urllib.parse.quote(addr)}/performance",
                                        timeout=timeout) as f:
                perf = json.load(f)
            last = perf[-1] if isinstance(perf, list) and perf else {}
            created = last.get("created")
            if created and int(dt.datetime.fromisoformat(created.replace("Z", "+00:00")).timestamp()) < t_now - PERF_MAX_AGE:
                continue
            outside = False
            for name, w in (last.get("workers") or {}).items():
                hr = float((w or {}).get("hashrate") or 0)
                if hr <= 0:
                    continue
                mine = addr.lower() in own_addresses if own_addresses else name.lstrip(".").lower() in own
                if mine:
                    own_hr += hr
                    own_workers += 1
                else:
                    other_hr += hr
                    outside = True
            if outside:
                others += 1
                seen_add(st["pool_out"], digest(addr.lower()), t_now)
    except (OSError, ValueError, AttributeError, TypeError, KeyError):
        return None
    if st.get("pool_track_t") is None:
        st["pool_track_t"] = t_now
    # the counter only grows while shares come in; it restarts at 0 with the pool
    if st["pool_valid"] is not None and valid > st["pool_valid"]:
        st["pool_share_t"] = t_now
    st["pool_valid"] = valid
    if st["pool_seen_t"] is None:
        st["pool_seen_t"] = t_now
    last = st["pool_share_t"]
    quiet_since = last if last is not None else st["pool_seen_t"]
    connected = stats.get("connectedMiners")
    return {
        "connected_miners": int(connected) if connected is not None else None,
        "last_share": last,
        "idle": (connected == 0) or (t_now - quiet_since >= POOL_IDLE),
        "quiet_since": quiet_since,
        "own_hashrate": own_hr,
        "own_workers": own_workers,
        "other_miners": others,
        "other_hashrate": other_hr,
    }


def count_peers(path, st):
    """The monitor's peers.csv (outside peers per node and reading, as keyed hashes): first and last time of every
    outside peer, read incrementally like blocks.csv."""
    new = read_new(path, st, "peers_offset", "peers_header")
    if new is None:
        st.update(peers_offset=0, peers_header=None)
        new = read_new(path, st, "peers_offset", "peers_header") or []
    for r in new:
        t = int(r["unix_time"])
        if st.get("peers_first_t") is None:
            st["peers_first_t"] = t
        for k in (r.get("outside_keys") or "").split(";"):
            if k:
                seen_add(st["peer_keys"], k, t)


def participation(st, a, pool_now, peer_rows, t_now):
    """Outside participation in numbers (criterion 7), never with an address or IP: miners at the pool, addresses paid
    by Sedra blocks (solo miners and any other pool) and nodes connected to the seeds, each now, in the last 24 h and
    since its counter started, with the first time an outside one was seen."""
    def summary(table, own=frozenset()):
        outside = {k: v for k, v in table.items() if k not in own}
        first = min((v[0] for v in outside.values()), default=None)
        return {"outside_24h": sum(1 for v in outside.values() if v[1] >= t_now - DAY),
                "outside_all": len(outside), "first_outside": first,
                "own_24h": sum(1 for k, v in table.items() if k in own and v[1] >= t_now - DAY),
                "own_all": sum(1 for k in table if k in own)}

    out = {}
    if a.pool_api and a.pool_id:
        out["pool"] = summary(st["pool_out"]) | {
            "since": st.get("pool_track_t"),
            "connected_now": pool_now["connected_miners"] if pool_now else None,
            "outside_now": pool_now["other_miners"] if pool_now else None}
    out["payouts"] = summary(st["scripts"], a.own_script_digests) | {
        "since": min((v[0] for v in st["scripts"].values()), default=None)}
    latest = {}
    for r in peer_rows:
        latest[r["node"]] = r
    if latest or st.get("peers_first_t") is not None:
        out["peers"] = summary(st["peer_keys"]) | {
            "since": st.get("peers_first_t"),
            "now": {n: int(r["outside_inbound"] or 0) + int(r["outside_outbound"] or 0) for n, r in latest.items()
                    if int(r["unix_time"]) >= t_now - STALE_SECONDS}}
    return out


def load_details(path):
    """The monitor's recent_blocks.json: {hash: details} of the newest Sedra blocks (parents, coinbase outputs, the
    SDM1 commitment of a merged block). Empty when the monitor does not write it."""
    try:
        with open(path) as f:
            return {d["hash"]: d for d in json.load(f) if isinstance(d, dict) and d.get("hash")}
    except (OSError, ValueError, TypeError):
        return {}


def load_own(path):
    """The operator's own identities (--own, a private file, see status_assets/own.example.json): worker names, pool
    miner addresses and Sedra payout scripts (hex). Never published; the page shows counts only."""
    if not path:
        return {}
    with open(path) as f:
        own = json.load(f)
    return {k: [str(x).strip().lower() for x in own.get(k, []) if str(x).strip()] for k in ("workers", "addresses", "scripts")}


FOUND_CATS = ("all", "sdr-merged", "sdr-native", "zkas", "kas", "shared")


def block_time(b):
    """A block's own time: its header timestamp, else the time the monitor saw it (its unix_time is the monitor's
    reading, the same for every block of one reading)."""
    ms = b.get("timestamp_ms")
    return int(ms) // 1000 if ms and ms.isdigit() and int(ms) > 0 else int(b["unix_time"])


def found_blocks(sedra_rows, zkas_rows, kas_blocks, since, top=FOUND_TOP, per_cat=FOUND_PER_CAT, until=None):
    """Blocks found since `since`, one row per piece of work. A merged-mined block's nonce is the first 8 bytes of its
    Kaspa parent's hash (the monitor's `nonce` column holds them as hex), and a Kaspa block found by the pool has that
    parent hash itself: so a Sedra block, a ZKas block and a pool Kaspa block with the same 16 hex digits come from one
    share. Native blocks are their own rows; every row carries its blocks' own time (header timestamp), so rows of
    the three coins interleave as they were found. A pool Kaspa block newer than `until` (the monitor's last reading)
    is held back: its Sedra and ZKas blocks may not be read yet, and it would look like a Kaspa block alone. Returns
    the counts per filter, the rows to show (the newest `top`, plus the newest `per_cat` of every filter, so each
    filter has rows) and how many Kaspa blocks wait. Hashes, scores and times only."""
    groups = {}

    def group(key, t):
        g = groups.setdefault(key, {"t": t, "parent": None, "kas": None, "sdr": None, "zkas": None})
        g["t"] = min(g["t"], t)
        return g

    for coin, rows in (("sdr", sedra_rows), ("zkas", zkas_rows)):
        for b in rows:
            if int(b["unix_time"]) < since:
                continue
            t = block_time(b)
            merged = b["kind"] == "merged" and b.get("nonce")
            g = group(("p", b["nonce"]) if merged else (coin, b["hash"]), t)
            if merged:
                g["parent"] = b["nonce"]
            if g[coin] is None or (merged and g[coin]["kind"] != "merged"):
                g[coin] = {"hash": b["hash"], "daa": int(b["daa_score"]), "kind": b["kind"],
                           "tag": tag(b.get("extra_data", "")), "red": b.get("red") == "1"}
    waiting = 0
    for k in kas_blocks or []:
        if k["t"] < since:
            continue
        if until is not None and k["t"] > until:
            waiting += 1
            continue
        g = group(("p", k["hash"][:16]), k["t"])
        g["parent"] = k["hash"][:16]
        g["kas"] = {"hash": k["hash"], "height": k["height"], "status": k["status"]}
    rows = []
    counts, pairs = Counter(), Counter()
    for g in groups.values():
        # how often one share counted for more than one coin, for the text: measured, not assumed
        if g["sdr"] and g["sdr"]["kind"] == "merged":
            pairs["sdr_merged"] += 1
            pairs["sdr_merged_with_kas"] += bool(g["kas"])
        if g["zkas"] and g["zkas"]["kind"] == "merged":
            pairs["zkas_merged"] += 1
            pairs["zkas_merged_with_kas"] += bool(g["kas"])
        if g["kas"]:
            pairs["kas"] += 1
            pairs["kas_with_sdr"] += bool(g["sdr"])
            pairs["kas_with_zkas"] += bool(g["zkas"])
        coins = [c for c in ("kas", "sdr", "zkas") if g[c]]
        native = len(coins) == 1 and g[coins[0]].get("kind") == "native"
        cats = ["all"]
        if g["sdr"]:
            cats.append("sdr-native" if g["sdr"]["kind"] == "native" else "sdr-merged")
        if g["zkas"]:
            cats.append("zkas")
        if g["kas"]:
            cats.append("kas")
        if len(coins) >= 2:
            cats.append("shared")
        counts.update(cats)
        names = [c.upper() for c in coins]
        label = f"{names[0]} native" if native else " + ".join(names) + (" merged" if len(coins) == 1 and coins[0] != "kas" else "")
        rows.append(g | {"coins": coins, "cats": cats, "label": label, "rare": len(coins) == 3})
    rows.sort(key=lambda g: (g["t"], (g["sdr"] or g["zkas"] or {}).get("daa", 0), g["parent"] or ""), reverse=True)
    show, shown = [], Counter()
    for i, g in enumerate(rows):
        cats = g["cats"][1:]
        if i < top or any(shown[c] < per_cat for c in cats):
            g["top"] = i < top
            show.append(g)
            shown.update(cats)
    return {"counts": {c: counts.get(c, 0) for c in FOUND_CATS}, "rows": show, "waiting": waiting,
            "pairs": dict(pairs), "all": rows}


def row_id(g):
    """The anchor of a row in the block view: its Kaspa parent's first 8 bytes for merged work, else its block hash."""
    if g.get("parent"):
        return "p" + g["parent"]
    b = g.get("sdr") or g.get("zkas") or g.get("kas") or {}
    return "b" + b.get("hash", "")


def record(g, det, zdet, own_digests=frozenset(), parents=False):
    """One row of the block view, as the page and the hourly history files keep it: the Kaspa block (if the work was
    one), the Sedra and ZKas blocks with the commitment their Kaspa parent's coinbase carries, exactly as it appears in
    that payload as text (SDM1 + base64url, ZKM1 + hex), and the Sedra coinbase amounts (ours or not, never a script)."""
    def coin(b, d):
        if not b:
            return None
        out = {"hash": b["hash"], "daa": b["daa"], "kind": b["kind"]}
        if b.get("red"):
            out["red"] = True
        if b.get("tag"):
            out["tag"] = b["tag"]
        if d:
            if d.get("commitment"):
                out["c"] = d["commitment"]
            if parents:
                out["parents"] = d.get("parents") or []
        return out

    sdr = coin(g["sdr"], det.get(g["sdr"]["hash"]) if g["sdr"] else None)
    d = det.get(g["sdr"]["hash"]) if g["sdr"] else None
    if sdr and d:
        sdr["amounts"] = [[o.get("value", 0), (digest(o.get("script") or "") in own_digests) if own_digests else None]
                          for o in d.get("coinbase_outputs") or []]
    return {"id": row_id(g), "t": g["t"], "p": g.get("parent"),
            "kas": dict(g["kas"]) if g["kas"] else None, "sdr": sdr,
            "zkas": coin(g["zkas"], zdet.get(g["zkas"]["hash"]) if g["zkas"] else None)}


def merge_record(old, new):
    """A row seen again: newer facts win, but what an earlier run knew is kept (a Kaspa block or a commitment the
    current inputs no longer reach)."""
    out = dict(new)
    for k in ("kas", "sdr", "zkas"):
        if not new.get(k):
            out[k] = old.get(k)
        elif old.get(k) and "c" in old[k] and "c" not in new[k]:
            out[k] = old[k] | new[k] | {"c": old[k]["c"]}
    return out


def write_history(out, rows, det, zdet, own_digests, t_now):
    """history/YYYY-MM-DDTHH.json (UTC hour of the row) for every row with a Kaspa parent, merged into what earlier
    runs wrote, and history/index.json with the hours and their row counts. Hours older than HISTORY_HOURS are
    deleted. Static files only; the block view's search fetches the one hour it needs."""
    hdir = os.path.join(out, HISTORY)
    os.makedirs(hdir, exist_ok=True)
    by_hour = {}
    for g in rows:
        if g.get("parent"):
            hour = dt.datetime.fromtimestamp(g["t"], dt.timezone.utc).strftime("%Y-%m-%dT%H")
            by_hour.setdefault(hour, []).append(record(g, det, zdet, own_digests))
    for hour, recs in by_hour.items():
        path = os.path.join(hdir, hour + ".json")
        try:
            with open(path) as f:
                old = {r["id"]: r for r in json.load(f)}
        except (OSError, ValueError, TypeError, KeyError):
            old = {}
        merged = dict(old)
        for r in recs:
            merged[r["id"]] = merge_record(old[r["id"]], r) if r["id"] in old else r
        text = json.dumps(sorted(merged.values(), key=lambda r: -r["t"]), separators=(",", ":"))
        if len(merged) != len(old) or any(merged[k] != old[k] for k in old):
            write_atomic(path, text)
    oldest = dt.datetime.fromtimestamp(t_now - HISTORY_HOURS * 3600, dt.timezone.utc).strftime("%Y-%m-%dT%H")
    index = []
    for name in sorted(os.listdir(hdir), reverse=True):
        hour = name[:-5]
        if not name.endswith(".json") or name == "index.json":
            continue
        if hour < oldest:
            os.remove(os.path.join(hdir, name))
            continue
        try:
            with open(os.path.join(hdir, name)) as f:
                index.append({"hour": hour, "rows": len(json.load(f))})
        except (OSError, ValueError):
            pass
    write_atomic(os.path.join(hdir, "index.json"), json.dumps(index))


def count_agreement(path, st, ignored=None):
    """First miss per node from agreement.csv. `ignored` ({(node, hash): daa_score}, from load_ignored) skips rows the
    operator found to be monitor artifacts; a stored first miss that is one of them is recounted from the start."""
    ignored = ignored or {}
    stale = any(ignored.get((n, m.get("hash"))) == m["daa_score"] or
                ("hash" not in m and m["daa_score"] in {d for (x, _), d in ignored.items() if x == n})
                for n, m in st["first_miss"].items())
    new = None if stale else read_new(path, st, "agree_offset", "agree_header")
    if new is None:
        st.update(agree_offset=0, agree_header=None, first_miss={})
        new = read_new(path, st, "agree_offset", "agree_header") or []
    for r in new:
        if (r["node"], r["hash"]) in ignored:
            continue
        if (r["present"] == "0" or r["is_chain_block"] == "0") and r["node"] not in st["first_miss"]:
            st["first_miss"][r["node"]] = {"daa_score": int(r["daa_score"]), "unix_time": int(r["unix_time"]),
                                           "hash": r["hash"]}


def load_ignored(path):
    """Agreement rows the operator found to be monitor artifacts, from the --criteria file:
    {"ignore_agreement": [{"node": "seed2", "hash": "...", "daa_score": 605064, "note": "why"}]}. Only that exact
    (node, hash) row is skipped; agreement.csv itself stays as written. Returns {(node, hash): daa_score}."""
    if not path:
        return {}
    try:
        with open(path) as f:
            items = json.load(f).get("ignore_agreement", [])
    except (OSError, ValueError, AttributeError):
        return {}
    out = {}
    for i in items if isinstance(items, list) else []:
        try:
            out[(str(i["node"]), str(i["hash"]))] = int(i["daa_score"])
        except (KeyError, TypeError, ValueError):
            continue
    return out


def load_criteria(path):
    """Operator file for the criteria the monitor cannot measure: {"4": {"status": "met", "note": "...",
    "link": "https://..."}, ...}. Status is one of waiting, running, met, passed, failed, open."""
    if not path:
        return {}
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    out = {}
    for k, v in data.items():
        if isinstance(v, dict) and v.get("status") in STATES:
            link = str(v.get("link", ""))
            out[str(k)] = {"status": v["status"], "note": str(v.get("note", ""))[:300],
                           "link": link if link.startswith("https://") else ""}
    return out


def load_report(path):
    """The public report, once it is out, from the same operator file: {"report": {"summary": "Passed, ...",
    "link": "https://...", "corrected": "2026-12-16", "note": "Sent to ...", "badge": "Report published · still
    running"}}. Empty while there is none: then step 5 says "after the run". Needs an https link."""
    if not path:
        return {}
    try:
        with open(path) as f:
            r = json.load(f).get("report")
    except (OSError, ValueError, AttributeError):
        return {}
    if not isinstance(r, dict) or not str(r.get("link", "")).startswith("https://") or not r.get("summary"):
        return {}
    return {k: str(r.get(k, ""))[:400] for k in ("summary", "link", "corrected", "note", "badge")}


def criteria_status(s, st, a, manual):
    """Live status of the SIP-0003 criteria. 1, 2, 3 and 8 come from the monitor's data (the operator file may still
    override them, e.g. with the ban test's result), 4 to 7 from the operator file. 9 (proposed addition, ZKas in the
    same coinbase) is live for the shared parents; rejections and double credit come from the operator file."""
    daa, act, ban = s["virtual_daa_score"], a.activation, s["ban_start"]
    old = set(a.old)
    upgraded_miss = {n: m for n, m in st["first_miss"].items() if n not in old}
    late_sdm1 = len(s["sdm1_blocks_after_ban_start"])
    after = st["after_activation"]
    first = st["first_merged"]
    out = {}

    if late_sdm1:
        out[1] = ("failed", f"{late_sdm1} block(s) with an SDM1 coinbase accepted after the ban start")
    elif daa < ban:
        out[1] = ("waiting", f"ban start at DAA {ban:,}, activation at DAA {act:,}")
    elif daa < act:
        out[1] = ("running", "self-parent ban active, no SDM1 coinbase accepted since; activation ahead")
    elif upgraded_miss:
        n, m = sorted(upgraded_miss.items(), key=lambda kv: kv[1]["daa_score"])[0]
        out[1] = ("failed", f"upgraded node {n} missed a reference chain block at DAA {m['daa_score']:,}")
    else:
        out[1] = ("met", "activation reached; every upgraded node has the reference chain; no SDM1 coinbase after the ban start")

    if daa < act:
        out[2] = ("waiting", "starts at the activation")
    elif after.get("merged") and after.get("native"):
        out[2] = ("met", f"since activation: {after['native']:,} native, {after['merged']:,} merged-mined"
                  + ("" if not upgraded_miss else "; but an upgraded node disagreed"))
        if upgraded_miss:
            out[2] = ("failed", out[2][1])
    else:
        out[2] = ("running", f"since activation: {after.get('native', 0):,} native, {after.get('merged', 0):,} merged-mined; both kinds needed")

    if not old:
        out[3] = ("open", "no old node configured on the monitor")
    else:
        notes, state = [], "met"
        for n in sorted(old):
            m = st["first_miss"].get(n)
            if not first:
                if m:
                    notes.append(f"{n} lost the chain at DAA {m['daa_score']:,} before any merged-mined block")
                    state = "failed"
                else:
                    notes.append(f"{n} follows the chain")
                    state = "waiting" if state != "failed" else state
            elif m and m["daa_score"] >= first["daa_score"]:
                notes.append(f"{n} stopped following at DAA {m['daa_score']:,} (first merged-mined block: {first['daa_score']:,})")
            elif m:
                notes.append(f"{n} lost the chain at DAA {m['daa_score']:,}, before the first merged-mined block")
                state = "failed"
            else:
                notes.append(f"{n} has not stopped yet (checked 100 DAA deep; first merged-mined block at {first['daa_score']:,})")
                state = "running" if state != "failed" else state
        out[3] = (state, "; ".join(notes))

    for n in (4, 5, 6, 7):
        out[n] = ("open", "recorded by the operator")

    reached = st["reached"].get("activation")
    if not reached:
        out[8] = ("waiting", "the two weeks start at the activation")
    elif upgraded_miss:
        out[8] = ("failed", "an upgraded node lost the reference chain; see the operator's report")
    else:
        days = (s["data_time"] - reached) / 86400
        out[8] = ("passed" if days >= 14 else "running", f"day {min(days, 99):.1f} of 14 since the activation")

    z = s["zkas"]
    if not z:
        out[9] = ("open", "no ZKas node configured on the monitor")
    elif s["shared_parents"]["count"]:
        out[9] = ("met", f"{s['shared_parents']['count']:,} Kaspa parents produced both a Sedra and a ZKas block; "
                         "rejections and double credit are checked in the logs and the pool's accounting")
    elif daa < act:
        out[9] = ("waiting", f"Sedra merged mining starts at the activation; ZKas blocks so far: {sum(z['blocks_all_time'].values()):,}")
    else:
        out[9] = ("running", "no Kaspa parent with both a Sedra and a ZKas block seen yet")

    rows = []
    for n, text in CRITERIA:
        state, note = out[n]
        link = ""
        if str(n) in manual:
            m = manual[str(n)]
            state, note, link = m["status"], m["note"] or note, m["link"]
        rows.append({"n": n, "text": text, "status": state, "note": note, "link": link})
    return rows


def reading_order(last_pos, latest):
    """The nodes in the order of the monitor's newest reading (it writes them in its --node order, the reference
    first); nodes the monitor no longer reads (no row in the last 5 minutes) after them. The order of first appearance
    in a tail read is not that: the tail starts at any row of a reading, so the first node seen changes as the file
    grows (seen 2026-12-04: the header showed old-go's frozen DAA score and 0 DAA/s)."""
    newest = max((int(r["unix_time"]) for r in latest.values()), default=0)
    return sorted(last_pos, key=lambda n: (int(latest[n]["unix_time"]) < newest - STALE_SECONDS, last_pos[n]))


def reference_node(order, a):
    """The node the header's DAA score and rate come from: --reference if given, else the first node of the newest
    reading that is not an old node. Never an --old node: it stops at the first merged-mined block."""
    if getattr(a, "reference", "") and a.reference in order and a.reference not in a.old:
        return a.reference
    return next((n for n in order if n not in a.old), order[0] if order else None)


def build(a):
    os.makedirs(a.out, exist_ok=True)
    state_path = os.path.join(a.out, STATE)
    st = load_state(state_path)
    ban_start = max(0, a.activation - 2 * a.finality)
    t_now = now()
    count_blocks(os.path.join(a.monitor_dir, "blocks.csv"), st, a, ban_start, t_now)
    ignored = load_ignored(a.criteria)
    count_agreement(os.path.join(a.monitor_dir, "agreement.csv"), st, ignored)
    count_zkas(os.path.join(a.monitor_dir, "zkas_blocks.csv"), st, t_now)
    count_shared(os.path.join(a.monitor_dir, "shared_parents.csv"), st)
    count_peers(os.path.join(a.monitor_dir, "peers.csv"), st)
    window_prune(st["w24"], t_now)
    window_prune(st["zw24"], t_now)

    # nodes: the newest row per node, plus the DAA rate of the reference node over the last RATE_WINDOW seconds with
    # blocks (rows at DAA 0, before the first block, do not count)
    node_rows = tail_rows(os.path.join(a.monitor_dir, "nodes.csv"))
    latest, last_pos = {}, {}
    for i, r in enumerate(node_rows):
        latest[r["node"]] = r
        last_pos[r["node"]] = i
    order = reading_order(last_pos, latest)
    ref = reference_node(order, a)
    ref_ok = [r for r in node_rows if r["node"] == ref and r["status"] == "ok"]
    daa = int(ref_ok[-1]["virtual_daa_score"]) if ref_ok else 0
    rate = None
    win = [r for r in ref_ok if int(r["virtual_daa_score"] or 0) > 0
           and int(r["unix_time"]) >= int(ref_ok[-1]["unix_time"]) - RATE_WINDOW] if ref_ok else []
    if len(win) >= 2 and int(win[-1]["unix_time"]) - int(win[0]["unix_time"]) >= RATE_MIN_SPAN:
        rate = (int(win[-1]["virtual_daa_score"]) - int(win[0]["virtual_daa_score"])) / (
            int(win[-1]["unix_time"]) - int(win[0]["unix_time"]))
    data_time = max((int(r["unix_time"]) for r in node_rows), default=0)

    # network: difficulty and hashrate estimate of the reference node (monitor's network.csv, may be absent)
    net_rows = tail_rows(os.path.join(a.monitor_dir, "network.csv"), 500_000)
    net = net_rows[-1] if net_rows else None
    hash_series = [(int(r["unix_time"]), float(r["hashes_per_second"])) for r in net_rows
                   if int(r["unix_time"]) >= t_now - 86400 and r.get("hashes_per_second")]

    agree_rows = tail_rows(os.path.join(a.monitor_dir, "agreement.csv"), 300_000)
    agree = {r["node"]: r for r in agree_rows if (r["node"], r["hash"]) not in ignored}

    # recent blocks (the tail of blocks.csv, a few hours) and the last 24 h (the rolling window in the state)
    recent = deque(tail_rows(os.path.join(a.monitor_dir, "blocks.csv"), 4_000_000), maxlen=200_000)
    last24, tags24, payouts24 = window_sum(st["w24"], t_now)
    hour_rows = [b for b in recent if int(b["unix_time"]) >= t_now - 3600]
    last_hour = Counter(b["kind"] for b in hour_rows)
    recent_list = sorted(recent, key=lambda b: (int(b["daa_score"]), b["hash"]), reverse=True)[:RECENT]

    started = daa > 0
    if not started:
        phase, phase_key = "Not started yet · waiting for the first block", "native"
    elif daa >= a.activation:
        phase, phase_key = "Merged mining active", "merged"
    elif daa >= ban_start:
        phase, phase_key = "Native phase · self-parent ban active", "ban"
    else:
        phase, phase_key = "Native phase", "native"

    def eta(target):
        """When the chain reaches `target`. basis: "rate" (estimate from the recent block rate), "plan" (no rate yet:
        the announced start at the nominal rate), "stalled" (the DAA score did not advance) or "unknown" (neither)."""
        if started and daa >= target:
            return {"reached": True, "unix": st["reached"].get("ban" if target == ban_start else "activation"),
                    "basis": "reached"}
        if started and rate and rate > 0:
            return {"reached": False, "unix": int(t_now + (target - daa) / rate), "basis": "rate"}
        if rate is None and a.start_unix:
            start = a.start_unix if started else max(a.start_unix, t_now)
            return {"reached": False, "unix": int(start + target / NOMINAL_DAA_PER_SECOND), "basis": "plan"}
        return {"reached": False, "unix": None, "basis": "stalled" if started and rate is not None else "unknown"}

    nodes = []
    for n in order:
        r = latest[n]
        ag = agree.get(n)
        miss = st["first_miss"].get(n)
        nodes.append({
            "node": n,
            "role": "reference" if n == ref else ("old node (no merged mining)" if n in a.old else "upgraded"),
            "old": n in a.old,
            "reachable": r["status"] == "ok",
            "synced": r.get("is_synced") == "1",
            "virtual_daa_score": int(r["virtual_daa_score"]) if r["status"] == "ok" and r["virtual_daa_score"] else None,
            "peers": int(r["peers"]) if r["status"] == "ok" and r["peers"] else None,
            "version": r.get("server_version", "") if r["status"] == "ok" else "",
            "software": a.software.get(n) or ("Go sedrad" if n in a.old else "sedra-rusty (Rust)"),
            "about": a.about.get(n, ""),
            "seen": int(r["unix_time"]),
            "has_reference_chain": None if n == ref or not ag else (ag["present"] == "1" and ag["is_chain_block"] == "1"),
            "first_miss_daa": miss["daa_score"] if miss else None,
        })

    days = sorted(st["days"].items())[-30:]

    # ZKas (monitor --zkas): absent unless the monitor follows a ZKas node
    zkas = None
    zkas_nodes = tail_rows(os.path.join(a.monitor_dir, "zkas.csv"), 200_000)
    zrecent = tail_rows(os.path.join(a.monitor_dir, "zkas_blocks.csv"), 2_000_000)
    if zkas_nodes:
        zr = zkas_nodes[-1]
        zkas = {
            "node": zr["node"],
            "reachable": zr["status"] == "ok",
            "synced": zr.get("is_synced") == "1",
            "virtual_daa_score": int(zr["virtual_daa_score"]) if zr["status"] == "ok" and zr["virtual_daa_score"] else None,
            "version": zr.get("server_version", "") if zr["status"] == "ok" else "",
            "seen": int(zr["unix_time"]),
            "blocks_all_time": st["zkas_kinds"],
            "blocks_last_24h": dict(window_sum(st["zw24"], t_now)[0]),
            "blocks_per_day": dict(sorted(st["zkas_days"].items())[-30:]),
        }
    # blocks found, one row per piece of work (Sedra, ZKas and the pool's Kaspa testnet-10 blocks); the window is cut
    # to the oldest block the tail of blocks.csv still holds, so the counters never cover less than they say
    found_since = max(t_now - FOUND_WINDOW, min((int(b["unix_time"]) for b in recent), default=t_now))
    kas_blocks = pool_now = None
    if a.pool_api and a.pool_id:
        kas_blocks = pool_parent_blocks(a.pool_api, a.pool_id, found_since, st)
        pool_now = pool_activity(a.pool_api, a.pool_id, a.own_worker, st, t_now, own_addresses=a.own_addresses)
    # the monitor's last readings of both chains: a pool Kaspa block newer than that waits for the next run (the pool
    # records a block after it has submitted the Sedra and ZKas blocks of the same share, so an older one is matched)
    seen = [max((int(b["unix_time"]) for b in rows), default=0) for rows in (recent, zrecent) if rows]
    found = found_blocks(recent, zrecent, kas_blocks, found_since, until=min(seen) if seen else None)
    details = load_details(os.path.join(a.monitor_dir, "recent_blocks.json"))
    zdetails = load_details(os.path.join(a.monitor_dir, "zkas_recent_blocks.json"))
    for g in found["rows"]:
        g["id"] = row_id(g)
    listed = [record(g, details, zdetails, a.own_script_digests, parents=True) for g in found["rows"]]
    try:  # the history must never stop the status page
        write_history(a.out, found["all"], details, zdetails, a.own_script_digests, t_now)
    except (OSError, ValueError) as exc:
        print(f"history: {exc!r}", file=sys.stderr)
    found_status = {
        "since": found_since,
        "kas_known": kas_blocks is not None,
        "kas_waiting": found["waiting"],
        "pairs": found["pairs"],
        "counts": found["counts"],
        "rows": [{"unix_time": g["t"], "parent_prefix": g["parent"], "coins": g["coins"], "label": g["label"],
                  "filters": g["cats"], "newest": g["top"], "id": g["id"],
                  "kas": g["kas"], "sdr": g["sdr"], "zkas": g["zkas"]} for g in found["rows"]],
    }
    shared_recent = tail_rows(os.path.join(a.monitor_dir, "shared_parents.csv"), 100_000)[-8:]
    status = {
        "network": "sedra-testnet-10",
        "test_network": True,
        "generated": t_now,
        "data_time": data_time,
        "stale": t_now - data_time > STALE_SECONDS,
        "virtual_daa_score": daa,
        "daa_per_second": rate,
        "rate_window_seconds": RATE_WINDOW,
        "difficulty": float(net["difficulty"]) if net and net.get("difficulty") else None,
        "hashes_per_second": float(net["hashes_per_second"]) if net and net.get("hashes_per_second") else None,
        "phase": phase,
        "ban_start": ban_start,
        "activation": a.activation,
        "chain_start": {"unix": a.start_unix, "started": started},
        "ban_start_eta": eta(ban_start),
        "activation_eta": eta(a.activation),
        "blocks_all_time": st["kinds"],
        "blocks_last_24h": dict(last24),
        "blocks_last_hour": dict(last_hour),
        "blocks_since_activation": st["after_activation"],
        "blocks_per_day": dict(days),
        "share_per_tag": st["tags"],
        "tags_last_24h": dict(tags24),
        "distinct_payout_scripts_last_24h": payouts24,
        "first_merged_block": st["first_merged"],
        "sdm1_blocks_after_ban_start": [b for b in st["sdm1"] if b["daa_score"] >= ban_start],
        "nodes": nodes,
        "recent_blocks": [{k: b[k] for k in ("hash", "daa_score", "unix_time", "kind", "is_chain_block", "red")}
                          | {"tag": tag(b["extra_data"])} for b in recent_list],
        "blocks_found": found_status,
        "seeds": a.seed,
        "pool": a.pool,
        "pool_now": pool_now,
        "participation": participation(st, a, pool_now, tail_rows(os.path.join(a.monitor_dir, "peers.csv"), 200_000),
                                       t_now),
        "zkas": zkas,
        "shared_parents": {"count": st["shared_count"], "first": st["shared_first"],
                           "recent": [{k: r[k] for k in ("unix_time", "parent_prefix", "sedra_hash", "zkas_hash")}
                                      for r in reversed(shared_recent)]},
    }
    status["criteria"] = criteria_status(status, st, a, load_criteria(a.criteria))
    report = load_report(a.criteria)
    status["public_report"] = report or None
    if report and phase_key == "merged":  # the report is out and the testnet goes on (Nec 2026-12-18: no end date)
        status["phase"] = report["badge"] or "Report published · still running"
    ver = copy_assets(a.out)
    latest = None
    try:  # a report problem must never stop the status page
        sample = reports.sample_pool(a.pool_api, reports.pool_ids_of(a), t_now) if a.pool_api else None
        latest = reports.update(a, status, status["criteria"], read_new, a.out, sample, ver, ignored)
    except Exception as exc:  # noqa: BLE001
        print(f"reports: {exc!r}", file=sys.stderr)
    status["latest_report"] = ({"id": latest["id"], "url": f"{reports.DIR}/{latest['id']}.html",
                                "period": latest["period"], "summary": reports.headline(latest)} if latest else None)

    write_atomic(os.path.join(a.out, "status.json"), json.dumps(status, indent=1))
    write_atomic(os.path.join(a.out, "index.html"), render(status, a, phase_key, hash_series, ver))
    write_atomic(os.path.join(a.out, BLOCKS_PAGE), blocks_page(status, listed, ver))
    write_atomic(state_path, json.dumps(st))
    if a.publish:
        publish(a.out, a.publish)


def asset_published(name):
    """Whether a file of status_assets/ goes to the web: not the examples, not an operator's backups (`status.css.bak-
    <commit>`, left next to the installed files; until 2026-12-16 they were published too), not hidden files."""
    return not (name.endswith(".example.json") or ".bak" in name or name.startswith(".") or name.endswith("~"))


def copy_assets(out, src=None):
    """Copies status_assets/ next to this script into the output; returns a short content hash for the ?v= query, so
    browsers fetch a changed stylesheet at once."""
    src = src or os.path.join(os.path.dirname(os.path.abspath(__file__)), ASSETS)
    dst = os.path.join(out, ASSETS)
    os.makedirs(dst, exist_ok=True)
    h = hashlib.sha256()
    for name in sorted(os.listdir(src)):
        if not asset_published(name) or not os.path.isfile(os.path.join(src, name)):
            continue
        p = os.path.join(src, name)
        with open(p, "rb") as f:
            data = f.read()
        h.update(name.encode() + data)
        q = os.path.join(dst, name)
        try:
            with open(q, "rb") as f:
                same = f.read() == data
        except OSError:
            same = False
        if not same:
            shutil.copyfile(p, q)
            os.chmod(q, 0o644)
    return h.hexdigest()[:10]


def participation_panel(s, a):
    """Outside participation (criterion 7) in numbers: who mines at the pool, who is paid by Sedra blocks, which
    nodes connect to the seeds. Counts only; the operator's own addresses, workers and hosts come from the settings."""
    e = html.escape
    p = s.get("participation") or {}

    def when(t):
        return utc(t) if t else '<span class="muted">none yet</span>'

    def since(x):
        return f'<span class="muted small">since {utc(x["since"])}</span>' if x.get("since") else ""

    rows = []
    pool = p.get("pool")
    if pool:
        now = "-" if pool["outside_now"] is None else f'{pool["outside_now"]:,}'
        conn = "" if pool["connected_now"] is None else f' <span class="muted small">({pool["connected_now"]:,} connected now, ours included)</span>'
        rows.append(f'<tr><td>Miners at the testnet pool (by address){conn}</td><td class=num>{now}</td>'
                    f'<td class=num>{pool["outside_24h"]:,}</td><td class=num>{pool["outside_all"]:,} {since(pool)}</td>'
                    f'<td>{when(pool["first_outside"])}</td></tr>')
    pay = p.get("payouts")
    if pay:
        own = (f' <span class="muted small">(ours: {pay["own_24h"]:,} in 24 h)</span>' if a.own_script_digests else "")
        rows.append(f'<tr><td>Addresses paid by Sedra blocks (solo miners and other pools){own}</td><td class=num>-</td>'
                    f'<td class=num>{pay["outside_24h"]:,}</td><td class=num>{pay["outside_all"]:,} {since(pay)}</td>'
                    f'<td>{when(pay["first_outside"])}</td></tr>')
    peers = p.get("peers")
    if peers:
        now = " · ".join(f"{e(n)} {c:,}" for n, c in sorted(peers["now"].items())) or "-"
        rows.append(f'<tr><td>Nodes connected to our seeds</td><td class=num>{now}</td>'
                    f'<td class=num>{peers["outside_24h"]:,}</td><td class=num>{peers["outside_all"]:,} {since(peers)}</td>'
                    f'<td>{when(peers["first_outside"])}</td></tr>')
    if not rows:
        return ""
    unset = ("" if a.own_script_digests else " The settings list no payout scripts of ours yet, so every paid address "
             "counts as outside.")
    return f"""<section id="participation" class="panel"><h2>Outside participation</h2>
<p class="muted small">People outside this project, in numbers (pass criterion 7). Ours are not counted: the operator's
pool addresses and workers ({e(", ".join("." + w for w in a.own_worker))}), our payout addresses and our own hosts, as
listed in this page's settings.{unset} No address or IP is published. A node is counted by a keyed hash of its address,
so a node that reconnects counts once and a node whose address changes may count twice. The counters started at the
times shown; the first outside one is the time it was first seen.</p>
<div class="scroll"><table><thead><tr><th>outside</th><th class=num>now</th><th class=num>last 24 h</th><th class=num>all</th><th>first seen</th></tr></thead>
<tbody>{"".join(rows)}</tbody></table></div>
</section>"""


def record_html(r):
    """One row of the block view as HTML. assets/blocks.js renders history rows the same way; keep the two alike."""
    e = html.escape

    def full(h):
        return f'<span class="mono hash">{e(h)}</span>'

    def amounts(b):
        if not b.get("amounts"):
            return ""
        whose = {True: " · ours", False: " · not ours", None: ""}
        return ('<div class="small">coinbase: ' + ", ".join(f'{v / 1e8:,.8f} SDR{whose[o]}' for v, o in b["amounts"])
                + "</div>")

    parts = []
    k = r["kas"]
    if k:
        extra = (f' · DAA {k["height"]:,}' if k.get("height") else "") + (f' · {e(k["status"])}' if k.get("status") else "")
        parts.append(f'<h3>Kaspa testnet-10 block</h3><p>{full(k["hash"])}<br><a href="{KAS_EXPLORER}{e(k["hash"])}" '
                     f'rel="noopener">explorer</a> · <a href="{KAS_API}{e(k["hash"])}?includeTransactions=true" '
                     f'rel="noopener">API (JSON)</a>{extra}</p>')
    elif r["p"]:
        parts.append(f'<h3>Kaspa parent</h3><p>A Kaspa testnet-10 header whose hash starts with <span class="mono">'
                     f'{e(r["p"])}</span>. It met the Sedra or ZKas target but not Kaspa\'s, so it is not a Kaspa block and '
                     'no explorer has it: the header, its coinbase and the Merkle branch travel inside the Sedra or ZKas '
                     'block, and every node of that chain checks them.</p>')
    for key, name, tag_ in (("sdr", "Sedra testnet block", "SDM1"), ("zkas", "ZKas test block", "ZKM1")):
        b = r[key]
        if not b:
            continue
        kind = "merged-mined" if b["kind"] == "merged" else "native"
        tg = f' · tag {e(b["tag"])}' if b.get("tag") else ""
        line = (f'<h3>{name}</h3><p>{full(b["hash"])}<br>DAA {b["daa"]:,} · {kind}'
                f'{" · red" if b.get("red") else ""}{tg}</p>')
        if b.get("c"):
            line += (f'<p>In the Kaspa coinbase payload (as text): <span class="mono hash commit">{e(b["c"])}</span><br>'
                     f'<span class="muted small">the same in hex, as in the raw payload: <span class="mono hash">'
                     f'{e(b["c"].encode().hex())}</span></span></p>')
        elif b["kind"] == "merged":
            line += f'<p class="muted small">{tag_} commitment: not known here (block older than the monitor\'s details).</p>'
        line += amounts(b)
        if b.get("parents"):
            line += ('<details><summary class="small">direct parents</summary><ul class="plain">'
                     + "".join(f"<li>{full(h)}</li>" for h in b["parents"]) + "</ul></details>")
        parts.append(line)
    parent = f' · Kaspa parent {e(r["p"])}…' if r["p"] else ""
    return (f'<section class="panel block" id="{e(r["id"])}"><h2>{utc_s(r["t"])}{parent}</h2>'
            f'{"".join(parts)}</section>')


def blocks_page(s, records, ver):
    """blocks.html: every row of the "Blocks found" list with what is needed to check it, a "How to check" guide and
    a search over the last HISTORY_HOURS hours (assets/blocks.js and the hourly history files; without JavaScript the
    listed rows only). Payout scripts are never shown, only whether one is ours (--own)."""
    v = f"?v={ver}"
    body = "\n".join(record_html(r) for r in records) or '<section class="panel"><p class="muted">No blocks yet.</p></section>'
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Block details · Sedra testnet</title>
<link rel="stylesheet" href="{ASSETS}/status.css{v}"></head><body><main>
<section class="panel"><h1>Block details</h1>
<p>Every row of the <a href="index.html#found">Blocks found</a> list, updated <b>{utc_s(s['generated'])}</b>, and a search
over the last {HISTORY_HOURS} hours. Sedra and ZKas blocks come from our nodes (getBlock); Kaspa blocks from the testnet
pool. <b>TEST NETWORK:</b> testnet coins have no value.</p>
<form id="find" class="find" hidden><label for="find-q">Find a block (Kaspa, Sedra or ZKas hash)</label>
<input id="find-q" class="mono" size="66" maxlength="64" autocomplete="off" spellcheck="false">
<select id="find-hour" aria-label="hour (UTC)"><option value="">any hour, newest first</option></select>
<button type="submit">Find</button></form><div id="find-result" aria-live="polite"></div>
<noscript><p class="muted small">The search needs JavaScript; the rows below need none.</p></noscript></section>
<section class="panel" id="how"><h2>How to check a row</h2>
<ol>
<li>Open the Kaspa block: the <b>explorer</b> link, or the <b>API (JSON)</b> link
(<code>{KAS_API}&lt;hash&gt;?includeTransactions=true</code>).</li>
<li>Take the first transaction (the coinbase) and its <code>payload</code>, a hex string.</li>
<li>Turn the hex into text, for example
<code>python3 -c "import sys; print(bytes.fromhex(sys.argv[1]).decode('latin-1'))" &lt;payload&gt;</code>.</li>
<li>In that text, find the strings shown here: <code>SDM1…</code> for the Sedra block and <code>ZKM1…</code> for the ZKas
block, each exactly once. Or search the raw hex for the hex line shown under each.</li>
</ol>
<p class="small">Why that proves the link: each string is a hash of the Sedra or ZKas block's own header (without its
nonce) and of its chain's first block, so it fits that one block only, and the block's nonce must be the first 8 bytes of
the Kaspa block's hash (the "Kaspa parent" shown). Rows without a Kaspa block have no explorer page: there the Kaspa
header was a share that met the Sedra or ZKas target only, and the proof travels inside the Sedra or ZKas block, where
every node checks it (SIP-0001 §4.4). The ZKas chain is the pool's private test chain: no public explorer has it.</p>
</section>
{body}
</main><script src="{ASSETS}/blocks.js{v}" defer></script></body></html>
"""


def publish(out, target):
    """Copies the page to the public web host in one rsync call. The key used should be restricted on that host to
    this one directory (rrsync -wo), see contrib/testnet/README.md. --delay-updates puts all changed files in place at
    the end, so a visitor never gets a page that points at an asset version that is not there yet.

    One SSH connection per minute from the home network can trip the router's intrusion prevention (seen 2026-11-24:
    port 22 to the VPS blocked after about eight connections in a few minutes), so the unit sends rsync over a
    persistent SSH master connection (systemd/sedra-testnet-link.service). With $STATUS_PUSH_SOCKET set, the page
    is not pushed while that master socket is missing, instead of opening a new connection every minute."""
    sock = os.environ.get("STATUS_PUSH_SOCKET")
    if sock and (not os.path.exists(sock) or subprocess.run(
            ["ssh", "-S", sock, "-O", "check", "vps"], capture_output=True).returncode != 0):
        print(f"not published: no live SSH master on {sock} (sedra-testnet-link.service down?)")
        return
    files = [os.path.join(out, ASSETS), os.path.join(out, reports.DIR), os.path.join(out, "status.json"),
             os.path.join(out, BLOCKS_PAGE), os.path.join(out, "index.html")]
    subprocess.run(["rsync", "-rt", "--delay-updates", "--chmod=D755,F644", "--timeout=30", *files, target], check=True)
    hist = os.path.join(out, HISTORY)
    if os.path.isdir(hist):  # its own call: --delete removes hours older than a day there, and nothing else
        r = subprocess.run(["rsync", "-rt", "--delete", "--delay-updates", "--chmod=D755,F644", "--timeout=30", hist,
                            target])
        if r.returncode:  # the page itself is out; a refused --delete (rrsync -no-del) must not fail the run
            print(f"history not published: rsync exit {r.returncode}", file=sys.stderr)


def write_atomic(path, text):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def svg_days(days):
    """Stacked bars per UTC day, native below merged-mined. Server-side SVG: no script needed."""
    if not days:
        return '<p class="muted">No blocks recorded yet.</p>'
    w, h, gap = 640, 150, 4
    n = len(days)
    bw = max(6, (w - gap * (n - 1)) / n)
    top = max(1, max(sum(v.values()) for _, v in days))
    bars = []
    for i, (d, v) in enumerate(days):
        x = i * (bw + gap)
        nat, mer = v.get("native", 0), v.get("merged", 0)
        hn, hm = h * nat / top, h * mer / top
        label = html.escape(f"{d}: {nat:,} native, {mer:,} merged-mined")
        bars.append(f'<g><title>{label}</title><rect class="b-native" x="{x:.1f}" y="{h - hn:.1f}" width="{bw:.1f}" height="{hn:.1f}" rx="2"/>'
                    f'<rect class="b-merged" x="{x:.1f}" y="{h - hn - hm:.1f}" width="{bw:.1f}" height="{hm:.1f}" rx="2"/></g>')
    first, last = days[0][0], days[-1][0]
    return (f'<svg class="chart" viewBox="0 -20 {w} {h + 40}" role="img" aria-label="Blocks per day, native and merged-mined">'
            f'{"".join(bars)}<line class="axis" x1="0" y1="{h}" x2="{w}" y2="{h}"/>'
            f'<text x="0" y="{h + 18}">{first}</text><text x="{w}" y="{h + 18}" text-anchor="end">{last}</text>'
            f'<text x="{w}" y="-8" text-anchor="end">max {top:,}/day</text></svg>')


def svg_line(series):
    """Hashrate estimate over the last 24 h as a line."""
    if len(series) < 2:
        return '<p class="muted">Not enough samples yet.</p>'
    w, h = 640, 120
    t0, t1 = series[0][0], series[-1][0]
    top = max(v for _, v in series) or 1
    pts = " ".join(f"{(t - t0) / max(1, t1 - t0) * w:.1f},{h - v / top * (h - 6):.1f}" for t, v in series)
    return (f'<svg class="chart" viewBox="0 -20 {w} {h + 40}" role="img" aria-label="Hashrate estimate, last 24 hours">'
            f'<polyline class="line" points="{pts}"/><line class="axis" x1="0" y1="{h}" x2="{w}" y2="{h}"/>'
            f'<text x="0" y="{h + 18}">{utc(t0)}</text><text x="{w}" y="{h + 18}" text-anchor="end">{utc(t1)}</text>'
            f'<text x="{w}" y="-8" text-anchor="end">max {si(top, "H/s")}</text></svg>')


def coin_tree(v, zkas):
    """The hero's coin group: Kaspa on top, arrows down to Sedra (and ZKas when the monitor follows it). You mine Kaspa;
    the merged-mined coins come on top of it. One inline SVG, so it scales as a unit and the arrows take the theme's
    colour (currentColor)."""
    label = "Mine KAS, get SDR and/or ZKAS on top" if zkas else "Mine KAS, get SDR on top"
    if zkas:
        lows = (f'<image href="{ASSETS}/sedra.svg{v}" x="0" y="64" width="44" height="44"/>'
                f'<image href="{ASSETS}/zkas.svg{v}" x="88" y="64" width="44" height="44"/>'
                '<path d="M54 44 L30 64"/><path d="M78 44 L102 64"/>')
        caption = "mine KAS · get SDR and/or ZKAS"
    else:
        lows = f'<image href="{ASSETS}/sedra.svg{v}" x="44" y="64" width="44" height="44"/><path d="M66 46 L66 62"/>'
        caption = "mine KAS · get SDR on top"
    return (f'<figure class="hero-coins" title="{label}"><svg viewBox="0 0 132 108" role="img" aria-label="{label}">'
            '<defs><marker id="tip" viewBox="0 0 6 6" refX="5" refY="3" markerWidth="5" markerHeight="5" orient="auto">'
            '<path d="M0 0 L6 3 L0 6 z" fill="currentColor" stroke="none"/></marker></defs>'
            f'<image href="{ASSETS}/kaspa.svg{v}" x="44" y="0" width="44" height="44"/>'
            f'<g class="branch" marker-end="url(#tip)">{lows}</g></svg>'
            f'<figcaption>{caption}</figcaption></figure>')


FOUND_CHIPS = (("all", "All"), ("sdr-merged", "SDR merged"), ("sdr-native", "SDR native"), ("zkas", "ZKas"),
               ("kas", "KAS"), ("shared", "Shared (2+ coins)"))


def found_panel(s, v):
    """Blocks found, one row per piece of work, like puddlepool.com's "Blocks Found": a Kaspa testnet-10 share can give
    a KAS block, a merged-mined SDR block and a ZKas block, each checked against its own chain's target. Each row has a
    small triangle (Kaspa on top, Sedra and ZKas below, as in the hero) with the coins found lit. The filter chips are
    counters without JavaScript; status.js makes them filter the rows."""
    e = html.escape
    f = s["blocks_found"]
    c = f["counts"]
    chips = "".join(f'<span class="chip" data-filter="{k}"><b>{e(n)}</b> <span class="chip-n">{c.get(k, 0):,}</span></span>'
                    for k, n in FOUND_CHIPS if k != "kas" or f["kas_known"] or c.get("kas"))

    def tri(coins):
        return ('<span class="tri" aria-hidden="true">' + "".join(
            f'<img class="{k}{" on" if k in coins else ""}" src="{ASSETS}/{n}.svg{v}" alt="">'
            for k, n in (("kas", "kaspa"), ("sdr", "sedra"), ("zkas", "zkas"))) + "</span>")

    def block(b, what):
        if not b:
            return '<span class="muted">-</span>'
        red = ' <span class="pill bad">red</span>' if b.get("red") else ""
        kind = "" if b["kind"] == "merged" else ' <span class="muted small">native</span>'
        return (f'<span class="num">{what} {b["daa"]:,}</span>{kind}{red}'
                f'<div class="muted small mono">{e(b["hash"][:16])}…</div>')

    def kas_cell(r):
        k = r["kas"]
        if k:
            st = f' <span class="pill {"ok" if k["status"] == "confirmed" else "bad" if k["status"] == "orphaned" else "wait"}">{e(k["status"])}</span>' if k["status"] else ""
            return (f'<b class="coin-kas">KAS block</b>{st}{f" <span class=\"muted small\">DAA {k['height']:,}</span>" if k["height"] else ""}'
                    f'<div class="small mono hash"><a href="{KAS_EXPLORER}{e(k["hash"])}" rel="noopener" '
                    f'title="this block on the Kaspa testnet-10 explorer">{e(k["hash"])}</a></div>')
        if r["parent_prefix"]:
            return f'<span class="muted small">share, not a Kaspa block</span><div class="muted small mono">{e(r["parent_prefix"])}…</div>'
        return '<span class="muted">-</span>'

    rows = "".join(
        f'<tr class="found-row{" rare" if len(r["coins"]) == 3 else ""}{"" if r["newest"] else " extra"}" '
        f'data-filters="{" ".join(r["filters"])}"><td>{utc_s(r["unix_time"])[11:]}</td>'
        f'<td class="found-what">{tri(r["coins"])}<span class="found-label">{e(r["label"])}</span>'
        f'{" <span class=\"pill run\">all three</span>" if len(r["coins"]) == 3 else ""}'
        f' <a class="small" href="{BLOCKS_PAGE}#{e(r["id"])}">details</a></td>'
        f'<td>{kas_cell(r)}</td><td>{block(r["sdr"], "DAA")}'
        f'{f"<div class=\"muted small\">{e(r['sdr']['tag'])}</div>" if r["sdr"] and r["sdr"]["tag"] else ""}</td>'
        f'<td>{block(r["zkas"], "DAA")}</td></tr>'
        for r in f["rows"]) or '<tr><td colspan="5" class="muted">No blocks in this window yet.</td></tr>'
    kas_note = ("" if f["kas_known"] else
                " Kaspa testnet-10 blocks come from the testnet pool's API, which this page could not read just now.")
    if f.get("kas_waiting"):
        n = f["kas_waiting"]
        kas_note += (f" {n:,} newer Kaspa block{'s' if n != 1 else ''} of the pool appear{'' if n != 1 else 's'} with the "
                     "next update, once the monitor has read the Sedra and ZKas chains that far.")
    pr = f.get("pairs") or {}

    def pct(a, b):
        return f"{a:,} of {b:,} ({100 * a / b:.0f}%)"

    bits = []
    if f["kas_known"] and pr.get("sdr_merged"):
        bits.append(f"{pct(pr.get('sdr_merged_with_kas', 0), pr['sdr_merged'])} merged-mined Sedra blocks were Kaspa blocks too")
    if f["kas_known"] and pr.get("kas"):
        bits.append(f"{pct(pr.get('kas_with_sdr', 0), pr['kas'])} Kaspa blocks also gave a Sedra block, "
                    f"{pct(pr.get('kas_with_zkas', 0), pr['kas'])} a ZKas block")
    overlap = (f'<p class="small" id="found-overlap"><b>Measured, since {utc(f["since"])}:</b> {e("; ".join(bits))}.</p>'
               if bits else "")
    return f"""<section id="found" class="panel"><h2>Blocks found</h2>
<p class="found-intro">One piece of mining work, one row. The testnet pool checks each Kaspa testnet-10 share against each
chain's target on its own: a share can be a Sedra block, a ZKas block, a Kaspa block, or several at once. The Kaspa
header is the proof; a Kaspa block is not needed. How often a share counts for more than one coin depends on the pool's
share difficulty and on each network's difficulty, so the mix changes with the miners and over time; the line below
gives the measured numbers. Native Sedra blocks (mined directly, without Kaspa) have their own rows. A Kaspa block's
full hash links to the public Kaspa testnet-10 explorer, where its coinbase shows the <code>SDM1</code> commitment of the
Sedra block in the same row (see <a href="{BLOCKS_PAGE}">block details</a>). In the other rows the Kaspa header met the
Sedra or ZKas target but not Kaspa's: it is the proof inside the Sedra or ZKas block, not a Kaspa block, so no Kaspa
explorer has it. <i>Corrected
2026-12-01: an earlier version said that most Sedra and ZKas blocks come from shares that are not Kaspa blocks, and
that all three at once is rare. Corrected again 2026-12-01 (16:40 UTC): the first correction said that most
merged-mined Sedra blocks here are Kaspa blocks too, which did not hold with the operator's test miner; this page now
shows the measured share instead of a general claim.</i></p>
{overlap}
<div class="chips" role="group" aria-label="Filter the blocks">{chips}</div>
<p class="muted small">Counts since {utc(f["since"])} (up to the last 3 h). Rows are matched by the Kaspa parent: a
merged-mined block's nonce is the first 8 bytes of its parent's hash. Times are the blocks' own timestamps, in UTC. The ZKas chain is the pool's private
test chain.{kas_note}</p>
<div class="scroll"><table class="found"><thead><tr><th>found</th><th>work gave</th><th>Kaspa testnet-10</th><th>Sedra testnet</th><th>ZKas (test)</th></tr></thead>
<tbody>{rows}</tbody></table></div>
</section>"""


def eta_text(info):
    """A phase step's time line: reached, or the estimate with its basis."""
    if info["reached"]:
        return ("reached " + utc(info["unix"])) if info["unix"] else "reached"
    if info["basis"] == "rate" and info["unix"]:
        return f"estimated about {utc(info['unix'])} (recent block rate)"
    if info["basis"] == "plan" and info["unix"]:
        return f"planned about {utc(info['unix'])} (one block per second)"
    if info["basis"] == "stalled":
        return "no estimate while the chain is paused"
    return "estimated once the block rate is measured"


def stepper(s):
    """The phases as a row of steps (a column on phones), the current one highlighted. Same wording as sedra-project
    testnet/EXPLAINER.md "The phases"."""
    cs, ban, act = s["chain_start"], s["ban_start_eta"], s["activation_eta"]
    started = cs["started"]
    data_time = s["data_time"] or s["generated"]
    if act["reached"] and act["unix"]:
        end_unix = act["unix"] + TWO_WEEKS
        day = (data_time - act["unix"]) / 86400
        run_time = (f"day {min(day, 14):.1f} of 14 · earliest end {utc(end_unix)}" if day < 14 else
                    f"two weeks reached {utc(end_unix)}")
        current = 4 if day < 14 else 5
    else:
        run_time = (f"earliest end about {utc(act['unix'] + TWO_WEEKS)} (activation + 14 days)" if act["unix"] else
                    "earliest end: activation + 14 days")
        current = 2 if ban["reached"] else 1
    first_t = cs["unix"]
    steps = [
        ("Native phase", "from the start on 2026-11-27: normal Sedra mining with CPUs",
         ("started " + utc(first_t)) if started and first_t else "started" if started else
         (f"starts {utc(first_t)}" if first_t else "starts with the first block")),
        ("Ban active", f"DAA score {s['ban_start']:,}: the self-parent ban takes effect", eta_text(ban)),
        ("Merged mining active", f"DAA score {s['activation']:,}: merged-mined blocks become valid; native mining "
         "goes on", eta_text(act)),
        ("Two-week run", "at least two weeks of running after activation", run_time),
        ("Public report", "criterion by criterion, with the evidence; only if it passes is a mainnet plan discussed",
         "after the run"),
    ]
    rep = s.get("public_report")
    if rep:  # the report is out: every step is done, step 5 says what it found and where it is
        current = len(steps) + 1
    items = []
    for i, (name, what, when) in enumerate(steps, 1):
        cls = "done" if i < current or (i == 3 and act["reached"]) else "now" if i == current else "next"
        if i == 1 and not started:
            cls = "next"
        what_html, when_html = html.escape(what), html.escape(when)
        if i == 5 and rep:
            corrected = f", corrected {html.escape(rep['corrected'])}" if rep["corrected"] else ""
            what_html = (f'done. {html.escape(rep["summary"])} (<a href="{html.escape(rep["link"])}">report</a>'
                         f'{corrected}).')
            when_html = html.escape(rep["note"]) or "published"
        items.append(f'<li class="step {cls}"{" aria-current=\"step\"" if cls == "now" else ""}>'
                     f'<span class="step-n">{i}</span><div><b>{html.escape(name)}</b>'
                     f'<div class="step-what">{what_html}</div><div class="step-when">{when_html}</div>'
                     f'</div></li>')
    return f'<section class="stepper" aria-label="Phases of the testnet"><ol>{"".join(items)}</ol></section>'


def latest_card(s):
    """The newest 12-hour report, in short, with a link to it."""
    r = s.get("latest_report")
    if not r:
        return ('<section class="panel latest-report"><h2>12-hour reports</h2><p class="muted">The first report is '
                f'written at the next 00:00 or 12:00 UTC. <a href="{reports.DIR}/">All reports</a></p></section>')
    p = r["period"]
    lines = "".join(f"<li>{html.escape(x)}</li>" for x in r["summary"])
    return (f'<section class="panel latest-report"><h2>Latest 12-hour report</h2>'
            f'<p class="muted small">{html.escape(utc(p["start"]))} to {html.escape(utc(p["end"]))}</p>'
            f'<ul>{lines}</ul><p><a href="{html.escape(r["url"])}">Read the report</a> · '
            f'<a href="{reports.DIR}/">all reports</a></p></section>')


def explainer(s, links):
    """Plain-language "What is this?" for people who are not developers. Same text as sedra-project
    testnet/EXPLAINER.md, which owns it: change it there first, then here. The DAA scores come from the arguments; the
    dates are the documents' estimates."""
    g = html.escape(links["guide_url"])
    ex = html.escape(links["explainer_url"])
    crit = [
        "The switch happens exactly at the announced score, and all upgraded nodes stay on one chain. The ban starts "
        "when written.",
        "Merged-mined and normally mined blocks appear side by side, and every upgraded node accepts both.",
        "A node that was not upgraded follows until the first merged-mined block and then stops, as predicted.",
        "A brand-new node started after the switch can download and check the whole chain.",
        "The pool pays both test coins (Kaspa testnet and Sedra testnet) to the right miners.",
        "The Sedra wallet sends and receives test coins.",
        "At least one person outside this project runs a node or mines and reports what they saw.",
        "At least two weeks after the switch without the nodes disagreeing about the chain; every problem found is "
        "fixed and tested again.",
    ]
    items = "".join(f"<li>{html.escape(c)}</li>" for c in crit)
    return f"""<section id="about" class="panel explainer"><h2>What is this?</h2>
<p>A separate test network for Sedra, running since Friday 2026-11-27. Its coins are test coins: they have no value,
now or later, and there is no reward, airdrop or allocation for taking part. Nothing changes on Sedra mainnet: no
mainnet date is set, and supply, balances and rewards stay as they are. The testnet exists so that anyone can watch
the proposed merged-mining rules work, or fail, in public before anyone decides anything about mainnet.</p>
<details><summary>What is merged mining?</summary>
<p>Sedra and Kaspa use the same kind of mining work. Today a miner has to choose one of the two. With merged mining, a
Kaspa miner's work can count for a Sedra block too, without extra hashing: the pool puts a small Sedra tag into the
Kaspa block it is working on, and when the work is good enough for Sedra, that Kaspa header is the proof. ZKas is
already merge-mined with Kaspa this way, so one share could count for up to three coins: KAS, SDR and ZKas. Each chain
checks the share against its own target, so the share does not have to be a Kaspa block. How often one share counts for
more than one coin depends on how hard each target is: which target a share meets depends on the pool's share
difficulty and on each network's difficulty, so the mix changes with the miners and over time. On mainnet Kaspa's
target is far harder than Sedra's, so most merged-mined Sedra blocks would come from shares that are not Kaspa blocks.
On this testnet, from 14:36 to 16:29 UTC on 2026-12-01, with the operator's own test miner the only miner at the pool,
526 of 2,540 merged-mined Sedra blocks (21%) were Kaspa blocks too; of 684 Kaspa blocks, 526 (77%) also gave a Sedra
block and 324 (47%) a ZKas block. The status page shows the current numbers. <i>Corrected 2026-12-01: an earlier version
said that most merged-mined blocks come from shares that are not Kaspa blocks. Corrected again 2026-12-01 (16:40 UTC):
the first correction said that most merged-mined Sedra blocks on this testnet are Kaspa blocks too. That was seen with
the activation-check miner (until 09:49 UTC) and did not hold with the operator's test miner, as measured above.</i></p>
<p>Sedra gains the hashrate of every Kaspa miner whose pool chooses to merge-mine it. How much that is depends on how
many pools take part; at first it is one. Merged mining does not make Sedra "secured by Kaspa" as such: Sedra is as
strong as the hashrate that actually mines it. Normal (native) Sedra mining keeps working next to it.</p></details>
<details><summary>What is the self-parent ban?</summary>
<p>A merged-mined Sedra block must be proven by a Kaspa block, its "parent". The ban stops a Sedra block from carrying a
Sedra merged-mining tag in its own reward transaction, so it cannot pose as the parent of another Sedra block. Without
the ban, one piece of work could be counted twice. It starts two days before merged mining opens, so that no block
mined just before the switch can be used that way just after it.</p></details>
<details><summary>The phases</summary>
<p>The chain counts its progress with the DAA score, which grows by about one per second. The countdowns on this page
show live estimates for each step.</p>
<ol>
<li><b>Native phase</b> (from the start on 2026-11-27): normal Sedra mining with CPUs.</li>
<li><b>Ban start</b> at DAA score <b>{s['ban_start']:,}</b> (about 2026-11-29): the self-parent ban takes effect.</li>
<li><b>Activation</b> at DAA score <b>{s['activation']:,}</b> (about 2026-12-01): merged-mined blocks become valid.
Native mining goes on.</li>
<li><b>At least two weeks</b> of running after activation.</li>
<li><b>A public report</b>, criterion by criterion, with the evidence. Only if the testnet passes do the Sedra team and
this project talk about a mainnet plan.</li>
</ol>
<p>Every 12 hours (00:00 and 12:00 UTC) the status page publishes a short report in plain words on what happened:
<a href="{reports.DIR}/">reports</a>.</p>
<p><b>The old Go node (<code>old-go</code>)</b> runs Sedra's current software, never upgraded. It should follow the
chain until the first merged-mined block and then stop. That shows what happens to any node that does not upgrade.</p>
</details>
<details><summary>What we check</summary>
<ol>{items}
<li><i>Proposed extra, not one of the eight the Sedra team accepted:</i> one Kaspa block carries both a Sedra and a
ZKas tag; both chains accept their blocks, neither disturbs the other, and no share is paid twice. The ZKas side is a
private test chain used only by the testnet pool.</li>
</ol>
<p class="muted small">Live status of each: <a href="#criteria">pass criteria</a> below.</p></details>
<details><summary>How to help</summary>
<ul>
<li><b>Run a node</b>: <a href="{g}#4-run-a-node">guide §4</a>.</li>
<li><b>Mine</b>: until activation with a CPU, or one GPU at low intensity (<a href="{g}#6-mine-natively-sedra-only">guide
§6</a>, <a href="{g}#7-mine-merged-kaspa-testnet-10-and-sedra-testnet-at-once">§7</a>); after activation through the
testnet pool. Please no Kaspa ASICs.</li>
<li><b>No miner?</b> Ask the faucet for test coins (<a href="{g}#5-wallet">guide §5</a>).</li>
<li><b>Tell us what you see</b>, good or bad: a "Testnet report" issue (<a href="{g}#8-report-what-you-see">guide
§8</a>); progress is posted on <a href="{GITHUB}/sedra-project/issues/13">#13</a>.</li>
</ul></details>
<p class="muted small">This explains; it decides nothing. Same text as <a href="{ex}">EXPLAINER.md</a>; the rules are in
<a href="{GITHUB}/sedra-project/blob/main/proposals/SIP-0001-merged-mining.md">SIP-0001</a> and
<a href="{GITHUB}/sedra-project/blob/main/proposals/SIP-0003-public-testnet.md">SIP-0003</a>.</p>
</section>"""


def render(s, a, phase_key, hash_series, ver):
    e = html.escape
    links = {k: getattr(a, k) or v for k, v in DEFAULTS.items()}

    def yesno(v, good="yes", bad="no"):
        if v is None:
            return '<span class="muted">-</span>'
        return f'<span class="pill ok">{good}</span>' if v else f'<span class="pill bad">{bad}</span>'

    def countdown(label, target, info, key):
        pct = min(100.0, 100.0 * s["virtual_daa_score"] / target) if target else 100.0
        basis = info.get("basis", "rate" if info["unix"] else "unknown")
        remaining = max(0, target - s["virtual_daa_score"])
        where = f"DAA {target:,} · {remaining:,} to go"
        unix, cls = "", ""
        if info["reached"]:
            left, cls = "active", "done"
            first = s["first_merged_block"]
            if key == "act" and first:
                note = (f"merged mining active since block {first['hash'][:16]}… (DAA {first['daa_score']:,}, "
                        f"{utc(first['unix_time'])})")
            else:
                note = f"reached{' ' + utc(info['unix']) if info['unix'] else ''}"
            where = f"DAA {target:,}"
        elif basis == "rate":
            unix, left = info["unix"], f"~{span(info['unix'] - s['generated'])}"
            note = (f"about {utc(info['unix'])}, estimated from the current block rate "
                    f"({s['daa_per_second']:.2f} DAA/s over the last 30 min)")
        elif basis == "plan":
            unix, left = info["unix"], f"~{span(info['unix'] - s['generated'])}"
            note = f"planned about {utc(info['unix'])} (one block per second from the start)"
        elif basis == "stalled":
            left, note = "paused", "no estimate: the DAA score has not advanced in the last 30 minutes"
        else:
            left, note = "-", "estimated once the block rate is measured"
        return (f'<div class="card countdown {cls}"><div class="card-label">{label}</div>'
                f'<div class="big" data-eta="{unix}" data-kind="estimate" id="cd-{key}">{e(left)}</div>'
                f'<div class="bar"><i style="width:{pct:.1f}%"></i></div>'
                f'<div class="muted small">{where} · {e(note)}</div></div>')

    def start_card():
        cs = s["chain_start"]
        if cs["started"] or not cs["unix"]:
            return ""
        due = cs["unix"] > s["generated"]
        left = f"in {span(cs['unix'] - s['generated'])}" if due else "any moment now"
        return (f'<section class="card countdown launch"><div class="card-label">Chain starts (genesis, first blocks)</div>'
                f'<div class="big" data-eta="{cs["unix"] if due else ""}" data-kind="fixed" id="cd-start">{e(left)}</div>'
                f'<div class="muted small">{utc(cs["unix"])}<span class="local-time" data-unix="{cs["unix"]}" hidden></span>'
                f' · a fixed time; the countdowns below are planned at one block per second until blocks come</div></section>')

    def chain_cell(n):
        if n["role"] == "reference":
            return '<span class=muted>reference</span>'
        if n["old"] and n["has_reference_chain"] is False and s["activation_eta"]["reached"]:
            # the old node leaving the chain at activation is criterion 3 working, not a failure
            return '<span class="pill wait" title="expected: an old node rejects merged-mined blocks">no, as expected</span>'
        return yesno(n["has_reference_chain"])

    def node_cell(n):
        about = n["about"]
        if n["old"]:
            plan = (f"stops following at the first merged-mined block (activation DAA {s['activation']:,}; criterion 3)"
                    if not s["activation_eta"]["reached"] else
                    "stopped following at the first merged-mined block, as predicted (criterion 3)"
                    if n["has_reference_chain"] is False else
                    "expected to stop following at the first merged-mined block (criterion 3)")
            about = f"{about}; {plan}" if about else plan[0].upper() + plan[1:]
        return f"<b>{e(n['node'])}</b>" + (f'<div class="node-about">{e(about)}</div>' if about else "")

    def software_cell(n):
        ver = f'<div class="muted small mono">reports v{e(n["version"])}</div>' if n["version"] else ""
        return f"{e(n['software'])}{ver}"

    role_name = {"reference": "upgraded, reference", "upgraded": "upgraded"}
    ok_nodes = sum(1 for n in s["nodes"] if n["reachable"])
    peers = [n["peers"] for n in s["nodes"] if n["peers"] is not None]
    rows_nodes = "".join(
        f"<tr><td>{node_cell(n)}</td><td>{software_cell(n)}</td><td>{e(role_name.get(n['role'], n['role']))}</td>"
        f"<td>{yesno(n['reachable'])}</td><td>{yesno(n['synced'])}</td>"
        f"<td class=num>{f'{n['virtual_daa_score']:,}' if n['virtual_daa_score'] is not None else '-'}</td>"
        f"<td class=num>{n['peers'] if n['peers'] is not None else '-'}</td>"
        f"<td>{chain_cell(n)}</td>"
        f"<td class=num>{f'{n['first_miss_daa']:,}' if n['first_miss_daa'] is not None else '<span class=muted>none</span>'}</td></tr>"
        for n in s["nodes"]) or '<tr><td colspan="9" class="muted">No node data yet.</td></tr>'
    tags = sorted(s["share_per_tag"].items(), key=lambda kv: -kv[1])[:12]
    total = max(1, sum(s["blocks_all_time"].values()))
    rows_tags = "".join(
        f"<tr><td>{e(k.split('|')[0])}</td><td><span class=\"kind {e(k.split('|')[1])}\">{'merged-mined' if k.split('|')[1] == 'merged' else e(k.split('|')[1])}</span></td>"
        f"<td class=num>{v:,}</td><td class=num>{100 * v / total:.1f}%</td>"
        f"<td class=num>{s['tags_last_24h'].get(k.split('|')[0], 0):,}</td></tr>" for k, v in tags) \
        or '<tr><td colspan="5" class="muted">No blocks yet.</td></tr>'
    rows_crit = "".join(
        f'<li class="crit {STATES[c["status"]][1]}"><span class="crit-n">{c["n"]}</span><div><div class="crit-text">{e(c["text"])}</div>'
        f'<div class="crit-note">{e(c["note"])}'
        f'{f" · <a href=\"{e(c["link"])}\">evidence</a>" if c["link"] else ""}</div></div>'
        f'<span class="pill {STATES[c["status"]][1]}">{STATES[c["status"]][0]}</span></li>' for c in s["criteria"])
    first = s["first_merged_block"]
    first_txt = (f'DAA {first["daa_score"]:,}<span class="muted small mono">{e(first["hash"][:16])}… · {utc(first["unix_time"])}</span>'
                 if first else 'none yet<span class="muted small">expected at the activation</span>')
    late_sdm1 = len(s["sdm1_blocks_after_ban_start"])
    stale = ('<div class="alert" id="stale">The monitor data is older than five minutes: this page may be out of date.</div>'
             if s["stale"] else '<div class="alert" id="stale" hidden></div>')
    rate = f"{s['daa_per_second']:.2f}" if s["daa_per_second"] else "-"
    seeds = "".join(f"<li><code>{e(x)}</code></li>" for x in s["seeds"]) or "<li class=muted>public seed addresses follow</li>"
    pool = f"<code>{e(s['pool'])}</code>" if s["pool"] else '<span class="muted">public pool address follows</span>'
    pn = s["pool_now"]
    idle = ""
    if pn and pn["idle"] and phase_key == "merged":
        since = pn["last_share"] or pn["quiet_since"]
        when = ("no share since " if pn["last_share"] else "no share seen since ") + utc(since)
        idle = (f'<div class="alert notice" id="pool-idle"><b>Merged mining is active, but no miner is '
                f'{"connected to" if pn["connected_miners"] == 0 else "mining at"} the pool right now</b> '
                f'({e(when)}). Native Sedra blocks go on; merged-mined blocks come back when someone mines at the '
                f'pool.</div>')
    pool_miners = ""
    if pn:
        parts = []
        if pn["own_workers"]:
            parts.append(f"our own test miner, {si(pn['own_hashrate'], 'H/s')}")
        if pn["other_miners"]:
            parts.append(f"{pn['other_miners']} other miner{'s' if pn['other_miners'] != 1 else ''}, "
                         f"{si(pn['other_hashrate'], 'H/s')}")
        conn = pn["connected_miners"]
        head = (f"{conn} miner{'s' if conn != 1 else ''} connected" if conn is not None else "Miners")
        body = "; ".join(parts) if parts else "no hashrate reported"
        pool_miners = (f'<p class="small" id="pool-miners"><b>At the pool now:</b> {e(head)}: {e(body)}.</p>'
                       '<p class="muted small">"Our own test miner" is the operator’s miner (worker '
                       f'{e(", ".join("." + w for w in a.own_worker))}): it keeps the pool busy and is not outside '
                       'participation (criterion 7).</p>')
    report = f'<a href="{reports.DIR}/">12-hour reports</a>' + (
        f' · <a href="{e(a.report_url)}">report a problem (#13)</a>' if a.report_url else "")
    h24 = s["blocks_last_24h"]
    h1 = s["blocks_last_hour"]
    merged_share_1h = 100 * h1.get("merged", 0) / max(1, sum(h1.values()))
    v = f"?v={ver}"
    z = s["zkas"]
    sp = s["shared_parents"]
    coins = coin_tree(v, bool(z))
    zkas_html = ""
    if z:
        zall, z24 = z["blocks_all_time"], z["blocks_last_24h"]
        rows_pairs = "".join(
            f"<tr><td>{utc_s(r['unix_time'])[5:]}</td><td class=mono>{e(r['parent_prefix'])}…</td>"
            f"<td class=mono>{e(r['sedra_hash'][:16])}…</td><td class=mono>{e(r['zkas_hash'][:16])}…</td></tr>"
            for r in sp["recent"]) or '<tr><td colspan="4" class="muted">None yet: Sedra blocks are merged-mined from the activation on.</td></tr>'
        ztip = f"{z['virtual_daa_score']:,}" if z["virtual_daa_score"] is not None else "-"
        zkas_html = f"""
<h3 id="zkas">ZKas test chain under the same Kaspa parents</h3>
<p class="muted small">The testnet pool also merges a private ZKas test chain (pool only, not a public network), as the mainnet pool
would. A Sedra block and a ZKas block share a Kaspa parent when their nonces match: on both chains a merged-mined block's nonce
is the first 8 bytes of its parent's hash.</p>
<div class="grid4 inner">
<div class="card"><div class="card-label"><span class="sw merged"></span>ZKas merged-mined</div><div class="big">{zall.get('merged', 0):,}</div><div class="muted small">last 24 h: {z24.get('merged', 0):,} · native {zall.get('native', 0):,}</div></div>
<div class="card"><div class="card-label">Shared Kaspa parents</div><div class="big {'good' if sp['count'] else ''}">{sp['count']:,}</div><div class="muted small">one parent, a Sedra and a ZKas block</div></div>
<div class="card"><div class="card-label">ZKas tip (DAA)</div><div class="big">{ztip}</div><div class="muted small">{'reachable' if z['reachable'] else 'unreachable'} · {'synced' if z['synced'] else 'not synced'}</div></div>
<div class="card"><div class="card-label">ZKas node</div><div class="big medium">{e(z['node'])}<span class="muted small mono">{e(z['version']) or '-'}</span></div></div>
</div>
<div class="chart-grid">
<div><h3>ZKas blocks per day</h3><div class="legend"><span><i class="sw native"></i>native</span><span><i class="sw merged"></i>merged-mined</span></div>{svg_days(list(z['blocks_per_day'].items()))}</div>
<div><h3>Newest shared parents</h3><div class="scroll"><table><thead><tr><th>seen (UTC)</th><th>Kaspa parent</th><th>Sedra block</th><th>ZKas block</th></tr></thead><tbody>{rows_pairs}</tbody></table></div></div>
</div>"""
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="60">
<title>Sedra Testnet Status · TEST NETWORK</title>
<meta name="description" content="Live status of the Sedra merged-mining public testnet (sedra-testnet-10). Test coins only, no value.">
<meta name="robots" content="index, nofollow">
<link rel="icon" type="image/svg+xml" href="{ASSETS}/logo.svg{v}">
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Fira+Code:wght@400;500&family=Inter:wght@400;500;600;700&family=Orbitron:wght@700;800&family=Space+Grotesk:wght@500;600;700&display=swap" rel="stylesheet">
<link rel="stylesheet" href="{ASSETS}/status.css{v}">
<script>try{{var t=localStorage.getItem("theme");if(t)document.documentElement.setAttribute("data-theme",t)}}catch(e){{}}</script>
</head><body class="phase-{phase_key}" data-generated="{s['generated']}" data-data-time="{s['data_time']}">
<header class="top">
<div class="testnet-banner" role="note"><b>TESTNET</b> — test coins, no value.<span class="wide"> Nothing here concerns Sedra mainnet.</span></div>
<div class="top-inner">
<a class="brand" href="{e(links['home_url'])}" title="Back to puddlepool.com"><span class="halo"><img src="{ASSETS}/logo.svg{v}" alt=""></span>
<span class="brand-text"><span class="brand-name">puddlepool.com</span><span class="brand-badge">Sedra testnet status</span></span></a>
<nav class="top-nav"><a href="#about">What is this?</a><a href="{reports.DIR}/">Reports</a><a href="#join">Join</a><a href="#criteria">Pass criteria</a><a href="#blocks">Blocks</a><a href="#found">Found</a><a href="#participation">Participation</a><a href="#nodes">Nodes</a>
<a href="{e(links['home_url'])}">← puddlepool.com</a>
<button type="button" class="theme-btn" id="theme-btn" hidden aria-label="Switch light or dark theme">◐</button></nav>
</div></header>
<main>
<section class="hero">
{coins}
<div><h1>Sedra merged-mining testnet</h1>
<p class="lead">A public test of <a href="{e(links['sip_url'])}">SIP-0001 merged mining</a> on <code>sedra-testnet-10</code>,
with Kaspa testnet-10 as the parent chain. Native CPU blocks first, then merged-mined blocks next to them.</p>
<p class="muted small">Updated <span id="updated">{utc_s(s['generated'])}</span> · monitor data from {utc_s(s['data_time']) if s['data_time'] else 'never'}
· refreshes every minute · <a href="status.json">status.json</a>{' · ' + report if report else ''}</p></div>
<div class="phase-chip"><span class="dot"></span>{e(s['phase'])}</div>
</section>
{stepper(s)}
{stale}
{idle}
{explainer(s, links)}
<section class="grid4">
<div class="card"><div class="card-label">Virtual DAA score</div><div class="big">{s['virtual_daa_score']:,}</div><div class="muted small">{rate} DAA/s over the last 30 min</div></div>
<div class="card"><div class="card-label">Difficulty</div><div class="big">{si(s['difficulty'])}</div><div class="muted small">reference node</div></div>
<div class="card"><div class="card-label">Hashrate estimate</div><div class="big">{si(s['hashes_per_second'], 'H/s')}</div><div class="muted small">native + merged, last 1,000 blocks</div></div>
<div class="card"><div class="card-label">Nodes up</div><div class="big">{ok_nodes} / {len(s['nodes'])}</div><div class="muted small">peers per node: {', '.join(map(str, peers)) or '-'}</div></div>
</section>
{start_card()}
{latest_card(s)}
<section class="grid2">
{countdown("Self-parent ban starts", s['ban_start'], s['ban_start_eta'], "ban")}
{countdown("Merged mining activates", s['activation'], s['activation_eta'], "act")}
</section>

<section id="join" class="panel"><h2>Join the testnet</h2>
<div class="join-grid">
<a class="join-card" href="{e(links['guide_url'])}"><b>Participant guide</b><span>Run a node, make a wallet, mine natively or merged</span></a>
<a class="join-card" href="{e(links['faucet_url'])}"><b>Faucet</b><span>No miner? Open a "Testnet report" issue, type faucet, with your <code>sedratest:</code> address</span></a>
<a class="join-card" href="{e(links['release_url'])}"><b>Release 0.2.0-testnet.1</b><span>Signed tag, Linux binaries; refuses mainnet</span></a>
<a class="join-card" href="{e(links['checksums_url'])}"><b>Checksums</b><span>SHA256SUMS; verify before you run it (guide §3)</span></a>
</div>
<div class="join-cols"><div><h3>Seed nodes</h3><p class="muted small">Add with <code>--addpeer</code></p><ul class="plain">{seeds}</ul></div>
<div><h3>Merged-mining pool</h3><p>{pool}</p><p class="muted small">Kaspa testnet-10 stratum; your Sedra testnet address goes in the login (guide §7).</p>{pool_miners}</div></div>
</section>

<section id="criteria" class="panel"><h2>SIP-0003 pass criteria</h2>
<p class="muted small">Criteria 1, 2, 3 and 8 and the shared parents of 9 are read live from the monitor; 4 to 7 and the rest of 9 are recorded by the operator with evidence.
The final verdict is the dated public report, not this page.</p>
<ol class="crit-list">{rows_crit}</ol></section>

<section id="blocks" class="panel"><h2>Blocks</h2>
<div class="grid4 inner">
<div class="card"><div class="card-label"><span class="sw native"></span>Native</div><div class="big">{s['blocks_all_time'].get('native', 0):,}</div><div class="muted small">last 24 h: {h24.get('native', 0):,}</div></div>
<div class="card"><div class="card-label"><span class="sw merged"></span>Merged-mined</div><div class="big">{s['blocks_all_time'].get('merged', 0):,}</div><div class="muted small">last 24 h: {h24.get('merged', 0):,} · last hour {merged_share_1h:.0f}%</div></div>
<div class="card"><div class="card-label">First merged-mined block</div><div class="big medium">{first_txt}</div></div>
<div class="card"><div class="card-label">SDM1 coinbases after the ban start</div><div class="big {'bad' if late_sdm1 else 'good'}">{late_sdm1}</div><div class="muted small">must stay 0</div></div>
</div>
<div class="chart-grid">
<div><h3>Blocks per day</h3><div class="legend"><span><i class="sw native"></i>native</span><span><i class="sw merged"></i>merged-mined</span></div>{svg_days(list(s['blocks_per_day'].items()))}</div>
<div><h3>Hashrate estimate, 24 h</h3><div class="legend"><span><i class="sw line"></i>H/s (reference node)</span></div>{svg_line(hash_series)}</div>
</div>
<h3>Miners and pools seen (coinbase tag)</h3>
<p class="muted small">{s['distinct_payout_scripts_last_24h']:,} distinct payout addresses in the last 24 h (not listed).</p>
<div class="scroll"><table><thead><tr><th>tag</th><th>kind</th><th class=num>blocks</th><th class=num>share</th><th class=num>last 24 h</th></tr></thead><tbody>{rows_tags}</tbody></table></div>
{zkas_html}
</section>

{found_panel(s, v)}

{participation_panel(s, a)}

<section id="nodes" class="panel"><h2>Nodes</h2>
<p class="muted small">Upgraded nodes run the new Rust node (sedra-rusty, release with merged mining); the old node runs the
unchanged Go sedrad as a control. "Reports" is the version the node itself returns over RPC (the Rust node reports its
rusty-kaspa base version). "Has the chain": the node has the newest reference chain block that is at least 100 DAA deep,
on its selected chain. Upgraded nodes must always say yes; the old node says yes until the first merged-mined block and
is expected to say no from then on.</p>
<div class="scroll"><table><thead><tr><th>node</th><th>software</th><th>role</th><th>reachable</th><th>synced</th><th class=num>DAA</th><th class=num>peers</th><th>has the chain</th><th class=num>first miss (DAA)</th></tr></thead><tbody>{rows_nodes}</tbody></table></div>
</section>

</main>
<footer class="foot"><p><b>TEST NETWORK.</b> Testnet coins have no value and are never exchanged. This page is not an explorer and says nothing about a mainnet date.</p>
<p><a href="{e(links['home_url'])}">puddlepool.com</a> · <a href="{GITHUB}/sedra-project/tree/main/testnet">testnet docs</a> · <a href="{GITHUB}/sedra-rusty">sedra-rusty</a> · operated by Nec</p></footer>
<script src="{ASSETS}/status.js{v}" defer></script>
</body></html>
"""


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("monitor_dir")
    ap.add_argument("--out", required=True, help="directory the web server serves (or the staging directory for --publish)")
    ap.add_argument("--activation", type=int, default=345_600, help="merged-mining activation DAA (release 0.2.0-testnet.1: 345600)")
    ap.add_argument("--finality", type=int, default=86_400, help="finality depth (testnet: 86400)")
    ap.add_argument("--old", action="append", default=[], help="name of a node without merged mining (repeatable)")
    ap.add_argument("--reference", default="", help="node whose DAA score and rate the header shows (default: the "
                    "first node of the monitor's newest reading that is not --old; never an --old node)")
    ap.add_argument("--seed", action="append", default=[], help="public seed address to list (repeatable)")
    ap.add_argument("--pool", default="", help="public stratum address of the testnet pool")
    ap.add_argument("--report-url", default="", help="link to the reports (for example issue #13)")
    ap.add_argument("--software", action="append", default=[], metavar="NAME=TEXT",
                    help="software label of a node, e.g. 'seed1=sedra-rusty 0.2.0-testnet.1 (Rust)' (repeatable)")
    ap.add_argument("--about", action="append", default=[], metavar="NAME=TEXT",
                    help="one-line role of a node, e.g. 'seed2=independent public seed' (repeatable; no host names or IPs)")
    ap.add_argument("--start-time", default="", help="announced chain start in UTC, e.g. 2026-11-27T10:00:00Z: a "
                    "countdown to it until the first block")
    ap.add_argument("--criteria", default="", help="operator JSON for criteria 4-7 (see status_assets/criteria.example.json)")
    ap.add_argument("--pool-api", default="", help="the testnet pool's local API for the 12-hour reports' share "
                    "counts and found blocks, read only, e.g. http://127.0.0.1:4100")
    ap.add_argument("--pool-id", default="", help="the testnet pool's id in that API, e.g. kas-tn10-sdr-testnet")
    ap.add_argument("--own-worker", action="append", default=[], help="worker name of the operator's own test miner, "
                    f"shown as \"our own test miner\" (repeatable; default: {', '.join(OWN_WORKERS)})")
    ap.add_argument("--own", default="", help="private JSON of the operator's own identities: workers, pool miner "
                    "addresses, Sedra payout scripts (hex), see status_assets/own.example.json; never published")
    ap.add_argument("--publish", default="", help="rsync target, e.g. testnetlink@host:/ (a restricted key, see README)")
    for k, v in DEFAULTS.items():
        ap.add_argument("--" + k.replace("_", "-"), dest=k, default="", help=f"link (default {v})")
    a = ap.parse_args()
    a.own_worker = tuple(w.lstrip(".").lower() for w in a.own_worker) or OWN_WORKERS
    try:
        own = load_own(a.own)
    except (OSError, ValueError) as exc:
        ap.error(f"--own {a.own}: {exc}")
    a.own_worker = tuple(dict.fromkeys(a.own_worker + tuple(w.lstrip(".") for w in own.get("workers", []))))
    a.own_worker = tuple(dict.fromkeys(a.own_worker + tuple(w + "b" for w in a.own_worker if not w.endswith("b"))))
    a.own_addresses = frozenset(own.get("addresses", []))
    a.own_script_digests = frozenset(digest(x) for x in own.get("scripts", []))
    for k in ("software", "about"):
        pairs = {}
        for item in getattr(a, k):
            name, sep, text = item.partition("=")
            if not sep or not name.strip() or not text.strip():
                ap.error(f"--{k} expects NAME=TEXT, got {item!r}")
            pairs[name.strip()] = text.strip()
        setattr(a, k, pairs)
    a.start_unix = None
    if a.start_time:
        try:
            t = dt.datetime.fromisoformat(a.start_time.replace("Z", "+00:00"))
        except ValueError:
            ap.error(f"--start-time expects an ISO time such as 2026-11-27T10:00:00Z, got {a.start_time!r}")
        if t.tzinfo is None:
            ap.error("--start-time needs a time zone (Z for UTC)")
        a.start_unix = int(t.timestamp())
    build(a)


if __name__ == "__main__":
    main()
