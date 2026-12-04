"""SEDRA (#13): plain-language 12-hour reports of the Sedra testnet, written by status_page.py.

Each report covers one period between 00:00 and 12:00 UTC or between 12:00 and 24:00 UTC (the first starts at the chain
start; a first period shorter than six hours is joined to the next one). The page keeps running totals per period in
a state file next to its own (`.report-state.json`, not published) and reads only the rows the monitor added since the
last minute, so a report costs nothing extra to build. A period is written once the monitor's data has passed its end:
`reports/YYYY-MM-DD-HH.json` and `.html`, named after the period's end, plus `reports/index.html`. Periods the monitor
history covers are back-filled on the first run.

Sources: the monitor's CSV files (blocks, nodes, agreement, network, ZKas) and, with `--pool-api`, the testnet pool's
local API (read only): share counters from `/metrics` and reject reasons from `/api/pools`, sampled every minute, and
the blocks each pool found from `/api/pools/<id>/blocks` when a report is written. Share counts exist only from the
first sample on; earlier reports say so.

Never in a report: payout addresses (only how many), IP addresses, host names, node errors. The reports describe; the
verdict is the dated public pass report (SIP-0003), and every report says so.
"""
import datetime as dt
import html
import json
import os
import re
import urllib.request

PERIOD = 12 * 3600
MIN_FIRST = 6 * 3600  # a first period shorter than this is joined to the next one
SETTLE = 120  # seconds the monitor data must be past a period's end before it is written
STALL = 600  # the reference node's DAA score not advancing this long counts as a stall
STATE = ".report-state.json"
DIR = "reports"
REASONS = {  # Miningcore StratumError names -> plain words
    "LowDifficultyShare": "low difficulty",
    "DuplicateShare": "duplicate share",
    "JobNotFound": "stale (old job)",
    "MinusOne": "other",
    "Other": "other",
    "UnauthorizedWorker": "not logged in",
    "NotSubscribed": "not subscribed",
}
FOOTER = ("Test network: test coins have no value, now or later. Nothing changes on Sedra mainnet, and no mainnet "
          "date is set. This report describes what the monitor saw; the verdict is the dated public report at the end "
          "of the test. Problems or questions: issue #13.")


def utc(t):
    return dt.datetime.fromtimestamp(int(t), dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def boundary_after(t):
    """The first 00:00 or 12:00 UTC strictly after t."""
    return (int(t) // PERIOD + 1) * PERIOD


def period_end(t, chain_start):
    """The end of the period that holds time t (a unix time). Periods end at 00:00 and 12:00 UTC; the first one starts
    at the chain start and takes in the next period if it would be shorter than MIN_FIRST."""
    end = boundary_after(t)
    if chain_start:
        first = boundary_after(chain_start)
        if first - chain_start < MIN_FIRST and end == first:
            end = first + PERIOD
    return end


def period_id(end):
    return dt.datetime.fromtimestamp(end, dt.timezone.utc).strftime("%Y-%m-%d-%H")


def fresh():
    return {"offsets": {}, "headers": {}, "periods": {}, "done": [], "chain_start": None, "ref": None,
            "reached": {}, "first_merged": None, "first_miss": {}, "first_sdm1_late": None,
            "ref_last": None, "pool_last": {}, "pool_since": None, "cum": {"after": {}, "shared": 0}}


def load(path):
    st = fresh()
    try:
        with open(path) as f:
            st.update(json.load(f))
    except (OSError, ValueError):
        pass
    return st


def agg(st, end):
    key = str(end)
    if key not in st["periods"]:
        st["periods"][key] = {"blocks": {}, "red": 0, "sdm1_late": 0, "payouts": [], "tags": [], "after": {},
                              "nodes": {}, "agree": {}, "hash_sum": 0.0, "hash_n": 0, "difficulty": None,
                              "ref_first": None, "ref_last": None, "stall_max": 0, "stall_at": None,
                              "zkas": {}, "shared": 0, "pool": {}, "events": []}
    return st["periods"][key]


def event(p, t, text):
    if len(p["events"]) < 30:
        p["events"].append([int(t), text])


def update(a, status, criteria, read_new, out, pool_sample=None, ver="", ignored=None):
    """Called once per page build. Adds the monitor's new rows to the open periods, samples the pool, and writes
    every period that has ended. Returns the newest report's summary for the main page (or None). `ignored`
    ({(node, hash): daa_score}, status_page.load_ignored) skips agreement rows the operator found to be monitor
    artifacts, and drops a stored first miss that is one of them (reports already written stay as they are)."""
    ignored = ignored or {}
    os.makedirs(os.path.join(out, DIR), exist_ok=True)
    path = os.path.join(out, STATE)
    st = load(path)
    ban, act = status["ban_start"], status["activation"]
    old = set(a.old)
    for n in [n for n, m in st["first_miss"].items() if m["daa"] in {d for (x, _), d in ignored.items() if x == n}]:
        del st["first_miss"][n]

    def rows(fname):
        okey, hkey = "o:" + fname, "h:" + fname
        st["offsets"].setdefault(okey, 0)
        st["headers"].setdefault(hkey, None)
        box = {okey: st["offsets"][okey], hkey: st["headers"][hkey]}
        new = read_new(os.path.join(a.monitor_dir, fname), box, okey, hkey)
        if new is None:  # the file was replaced (reset of the testnet): start the reports over
            return None
        st["offsets"][okey], st["headers"][hkey] = box[okey], box[hkey]
        return new

    blocks = rows("blocks.csv")
    if blocks is None:
        st.clear()
        st.update(fresh())
        blocks = rows("blocks.csv") or []
    if st["chain_start"] is None:
        st["chain_start"] = a.start_unix or (int(blocks[0]["unix_time"]) if blocks else None)
    cs = st["chain_start"]
    if cs is None:
        save(path, st)
        return latest(out)

    def pe(t):
        return period_end(max(int(t), cs), cs)

    for b in blocks:
        t, daa, kind = int(b["unix_time"]), int(b["daa_score"]), b["kind"]
        p = agg(st, pe(t))
        p["blocks"][kind] = p["blocks"].get(kind, 0) + 1
        p["red"] += b.get("red") == "1"
        if daa >= act:
            p["after"][kind] = p["after"].get(kind, 0) + 1
        if b.get("payout_script") and b["payout_script"] not in p["payouts"] and len(p["payouts"]) < 5000:
            p["payouts"].append(b["payout_script"])
        tg = b["extra_data"].split("/", 1)[1] if "/" in b["extra_data"] else b["extra_data"]
        if tg and tg not in p["tags"] and len(p["tags"]) < 500:
            p["tags"].append(tg)
        if "SDM1" in b["extra_data"] and daa >= ban:
            p["sdm1_late"] += 1
            if st["first_sdm1_late"] is None:
                st["first_sdm1_late"] = t
                event(p, t, f"a block with a Sedra merged-mining tag in its own coinbase was accepted after the ban "
                            f"start (DAA {daa:,}); this must not happen")
        for name, target, text in (("ban", ban, "the self-parent ban started"),
                                   ("activation", act, "merged mining activated")):
            if daa >= target and name not in st["reached"]:
                st["reached"][name] = t
                event(p, t, f"{text} (DAA {target:,})")
        if kind == "merged" and st["first_merged"] is None:
            st["first_merged"] = {"t": t, "daa": daa}
            event(p, t, f"first merged-mined Sedra block (DAA {daa:,})")

    for r in rows("nodes.csv") or []:
        t, n = int(r["unix_time"]), r["node"]
        if t < cs:
            continue
        if st["ref"] is None:
            st["ref"] = n
        p = agg(st, pe(t))
        x = p["nodes"].setdefault(n, {"checks": 0, "ok": 0, "synced": 0, "peers_min": None, "peers_max": None,
                                      "version": ""})
        x["checks"] += 1
        if r["status"] != "ok":
            continue
        x["ok"] += 1
        x["synced"] += r.get("is_synced") == "1"
        if r.get("peers"):
            pr = int(r["peers"])
            x["peers_min"] = pr if x["peers_min"] is None else min(x["peers_min"], pr)
            x["peers_max"] = pr if x["peers_max"] is None else max(x["peers_max"], pr)
        x["version"] = r.get("server_version", "") or x["version"]
        if n == st["ref"] and r.get("virtual_daa_score"):
            daa = int(r["virtual_daa_score"])
            if p["ref_first"] is None:
                p["ref_first"] = [t, daa]
            p["ref_last"] = [t, daa]
            last = st["ref_last"]  # [time of the last advance, DAA then]
            if last is None or daa > last[1]:
                st["ref_last"] = [t, daa]
            elif daa > 0:
                gap = t - last[0]
                if gap > p["stall_max"]:
                    p["stall_max"], p["stall_at"] = gap, last[0]

    for r in rows("agreement.csv") or []:
        t, n = int(r["unix_time"]), r["node"]
        if t < cs or (n, r["hash"]) in ignored:
            continue
        p = agg(st, pe(t))
        x = p["agree"].setdefault(n, {"checks": 0, "misses": 0})
        x["checks"] += 1
        if r["present"] == "0" or r["is_chain_block"] == "0":
            x["misses"] += 1
            if n not in st["first_miss"]:
                st["first_miss"][n] = {"t": t, "daa": int(r["daa_score"])}
                if n in old:
                    expected = st["first_merged"] is not None and int(r["daa_score"]) >= st["first_merged"]["daa"]
                    event(p, t, f"the old Go node {n} stopped following the chain (DAA {int(r['daa_score']):,})"
                                + ("; expected after the first merged-mined block" if expected else
                                   "; not expected before any merged-mined block"))
                else:
                    event(p, t, f"upgraded node {n} did not have a block of the reference chain "
                                f"(DAA {int(r['daa_score']):,}); this must not happen")

    for r in rows("network.csv") or []:
        if int(r["unix_time"]) < cs:
            continue
        p = agg(st, pe(int(r["unix_time"])))
        if r.get("hashes_per_second"):
            p["hash_sum"] += float(r["hashes_per_second"])
            p["hash_n"] += 1
        if r.get("difficulty"):
            p["difficulty"] = float(r["difficulty"])

    for r in rows("zkas_blocks.csv") or []:
        p = agg(st, pe(int(r["unix_time"])))
        p["zkas"][r["kind"]] = p["zkas"].get(r["kind"], 0) + 1
    for r in rows("shared_parents.csv") or []:
        agg(st, pe(int(r["unix_time"])))["shared"] += 1

    if pool_sample:
        add_pool_sample(st, pool_sample, agg(st, pe(pool_sample["t"])))

    # write every period that has ended and that the monitor's data has passed
    data_time = status["data_time"]
    for key in sorted(st["periods"], key=int):
        end = int(key)
        if data_time < end + SETTLE:
            break
        p = st["periods"].pop(key)
        if period_id(end) in st["done"]:
            continue
        rep = report(st, p, end, a, status, criteria, old)
        write(out, rep, ver)
        st["done"].append(period_id(end))
    apply_corrections(out, load_corrections(getattr(a, "criteria", "")), ver)
    write_index(out, ver)
    save(path, st)
    return latest(out)


def add_pool_sample(st, s, p):
    """Adds the counters' growth since the previous sample to the period. A counter that went down means the pool
    restarted: its new value is all growth."""
    if st["pool_since"] is None:
        st["pool_since"] = s["t"]
    p.setdefault("pool_samples", 0)
    p["pool_samples"] += 1
    for pid, cur in s["pools"].items():
        last = st["pool_last"].get(pid)
        x = p["pool"].setdefault(pid, {"valid": 0, "invalid": 0, "reasons": {}})
        if cur.get("reasons") is None:
            x["reasons_unknown"] = True
        if last is not None:
            for k in ("valid", "invalid"):
                if cur.get(k) is not None and last.get(k) is not None:
                    x[k] += cur[k] - last[k] if cur[k] >= last[k] else cur[k]
            for r, v in (cur.get("reasons") or {}).items():
                lv = (last.get("reasons") or {}).get(r, 0)
                x["reasons"][r] = x["reasons"].get(r, 0) + (v - lv if v >= lv else v)
        st["pool_last"][pid] = cur


def sample_pool(api, pool_ids, t, timeout=3):
    """One reading of the pool's counters: {"t": t, "pools": {id: {"valid", "invalid", "reasons"}}}, or None when
    the API does not answer. Read only."""
    try:
        with urllib.request.urlopen(api.rstrip("/") + "/metrics", timeout=timeout) as f:
            metrics = f.read().decode(errors="replace")
        with urllib.request.urlopen(api.rstrip("/") + "/api/pools", timeout=timeout) as f:
            pools = json.load(f).get("pools", [])
    except (OSError, ValueError):
        return None
    out = {}
    for pid in pool_ids:
        # a labelled Prometheus counter appears only after its first increment: no line means 0
        out[pid] = {"valid": metric(metrics, "miningcore_valid_shares_total", pid) or 0,
                    "invalid": metric(metrics, "miningcore_invalid_shares_total", pid) or 0, "reasons": None}
    for p in pools:
        if p.get("id") in out:
            if p.get("rejectReasons") is not None:  # older pool builds do not report reasons
                out[p["id"]]["reasons"] = {str(k): int(v) for k, v in p["rejectReasons"].items()}
    return {"t": t, "pools": out}


def metric(text, name, pid):
    m = re.search(rf'^{name}\{{[^}}]*="{re.escape(pid)}"[^}}]*\}}\s+([0-9.eE+]+)\s*$', text, re.M)
    return int(float(m.group(1))) if m else None


def pool_blocks(api, pool_ids, start, end, timeout=5):
    """Blocks each pool found between start and end (counts only), from the pool API's block lists. None when the API
    does not answer."""
    if not api:
        return None
    out = {}
    try:
        for pid in pool_ids:
            n, page = 0, 0
            while page < 50:
                url = f"{api.rstrip('/')}/api/pools/{pid}/blocks?page={page}&pageSize=100"
                with urllib.request.urlopen(url, timeout=timeout) as f:
                    items = json.load(f)
                if not items:
                    break
                older = False
                for b in items:
                    t = dt.datetime.fromisoformat(b["created"].replace("Z", "+00:00")).timestamp()
                    if b.get("poolId", pid) != pid:  # the parent's list also holds its aux pools' blocks
                        continue
                    if start <= t < end:
                        n += 1
                    elif t < start:
                        older = True
                if older:
                    break
                page += 1
            out[pid] = n
    except (OSError, ValueError, KeyError):
        return None
    return out


def criteria_lines(st, p, end, status, criteria, old):
    """One plain line per criterion as of the period's end: (n, "waiting" | "looks fine so far" | "problem seen",
    note). Never a verdict."""
    ban, act = status["ban_start"], status["activation"]
    reached = {k: v for k, v in st["reached"].items() if v < end}
    fm = st["first_merged"] if st["first_merged"] and st["first_merged"]["t"] < end else None
    misses = {n: m for n, m in st["first_miss"].items() if m["t"] < end}
    up_miss = {n: m for n, m in misses.items() if n not in old}
    late = st["first_sdm1_late"] is not None and st["first_sdm1_late"] < end
    after = st["cum"]["after"]
    W, F, P = "waiting", "looks fine so far", "problem seen"
    out = []
    if late:
        out.append((1, P, "a block with a Sedra merged-mining tag in its own coinbase was accepted after the ban start"))
    elif up_miss and "activation" in reached:
        out.append((1, P, "an upgraded node left the chain after the switch"))
    elif "ban" not in reached:
        out.append((1, W, f"the ban starts at DAA {ban:,}"))
    elif "activation" not in reached:
        out.append((1, F, "the ban started on time; the switch is still ahead"))
    else:
        out.append((1, F, "the switch came at the announced score and the upgraded nodes stayed on one chain"))
    if "activation" not in reached:
        out.append((2, W, "starts at the switch"))
    elif up_miss:
        out.append((2, P, "an upgraded node disagreed about the chain"))
    elif after.get("merged") and after.get("native"):
        out.append((2, F, f"since the switch: {after['native']:,} native and {after['merged']:,} merged-mined blocks"))
    else:
        out.append((2, W, "both kinds of blocks still to come"))
    if not old:
        out.append((3, W, "no old node watched"))
    else:
        notes, state = [], F
        for n in sorted(old):
            m = misses.get(n)
            if not fm:
                if m:
                    notes.append(f"{n} lost the chain before any merged-mined block")
                    state = P
                else:
                    notes.append(f"{n} follows the chain, as expected before the switch")
            elif m and m["daa"] >= fm["daa"]:
                notes.append(f"{n} stopped at the first merged-mined block, as predicted")
            elif m:
                notes.append(f"{n} lost the chain before the first merged-mined block")
                state = P
            else:
                notes.append(f"{n} has not stopped yet")
                state = W if state != P else state
        out.append((3, state, "; ".join(notes)))
    by_n = {c["n"]: c for c in criteria}
    for n in (4, 5, 6, 7):
        c = by_n.get(n, {"status": "open", "note": ""})
        state = F if c["status"] in ("met", "passed") else P if c["status"] == "failed" else W
        note = c["note"] if c["status"] != "open" else "recorded by the operator when it happens"
        out.append((n, state, note))
    if "activation" not in reached:
        out.append((8, W, "the two weeks start at the switch"))
    elif up_miss:
        out.append((8, P, "an upgraded node left the chain"))
    else:
        days = (end - reached["activation"]) / 86400
        out.append((8, F, f"day {days:.1f} of 14"))
    if status.get("zkas") is None and not p["zkas"]:
        out.append((9, W, "no ZKas node watched"))
    elif st["cum"]["shared"]:
        out.append((9, F, f"{st['cum']['shared']:,} Kaspa blocks so far gave both a Sedra and a ZKas block"))
    else:
        out.append((9, W, "Sedra merged mining starts at the switch" if "activation" not in reached else
                    "no Kaspa block with both a Sedra and a ZKas block yet"))
    return out


def phase_at(st, end):
    r = {k: v for k, v in st["reached"].items() if v < end}
    if "activation" in r:
        return "merged mining active"
    if "ban" in r:
        return "native phase, self-parent ban active"
    return "native phase"


def report(st, p, end, a, status, criteria, old):
    cs = st["chain_start"]
    first = boundary_after(cs)
    start = cs if end <= first or (first - cs < MIN_FIRST and end == first + PERIOD) else end - PERIOD
    for k, v in p["after"].items():
        st["cum"]["after"][k] = st["cum"]["after"].get(k, 0) + v
    st["cum"]["shared"] += p["shared"]
    rf, rl = p["ref_first"], p["ref_last"]
    rate = (rl[1] - rf[1]) / (rl[0] - rf[0]) if rf and rl and rl[0] > rf[0] else None
    nodes = []
    for n, x in p["nodes"].items():
        ag = p["agree"].get(n, {"checks": 0, "misses": 0})
        miss = st["first_miss"].get(n)
        nodes.append({"node": n, "old": n in old, "reference": n == st["ref"],
                      "up_percent": round(100 * x["ok"] / x["checks"], 1) if x["checks"] else 0,
                      "synced_percent": round(100 * x["synced"] / x["ok"], 1) if x["ok"] else 0,
                      "peers_min": x["peers_min"], "peers_max": x["peers_max"], "version": x["version"],
                      "agreement_checks": ag["checks"], "agreement_misses": ag["misses"],
                      "stopped_following": bool(miss and miss["t"] < end)})
    pool_ids = pool_ids_of(a)
    found = pool_blocks(getattr(a, "pool_api", ""), list(pool_ids), start, end) if pool_ids else None
    rep = {
        "id": period_id(end),
        "network": "sedra-testnet-10",
        "test_network": True,
        "period": {"start": start, "end": end},
        "generated": status["generated"],
        "phase_at_end": phase_at(st, end),
        "events": sorted(p["events"]),
        "daa": {"start": rf[1] if rf else None, "end": rl[1] if rl else None},
        "blocks": p["blocks"],
        "red_blocks": p["red"],
        "daa_per_second": round(rate, 3) if rate is not None else None,
        "hashes_per_second_avg": p["hash_sum"] / p["hash_n"] if p["hash_n"] else None,
        "difficulty_end": p["difficulty"],
        "longest_stall_seconds": p["stall_max"] if p["stall_max"] >= STALL else 0,
        "stall_from": p["stall_at"] if p["stall_max"] >= STALL else None,
        "nodes": sorted(nodes, key=lambda x: (not x["reference"], x["old"], x["node"])),
        "sdm1_after_ban_start": p["sdm1_late"],
        "distinct_payout_addresses": len(p["payouts"]),
        "distinct_coinbase_tags": len(p["tags"]),
        "zkas_blocks": p["zkas"],
        "shared_parents": p["shared"],
        "pool": {"shares_recorded": bool(p.get("pool_samples")), "shares_since": st["pool_since"],
                 "by_pool": {pid: {"coin": coin, **p["pool"].get(pid, {"valid": None, "invalid": None,
                                                                      "reasons": {}}),
                                   "blocks_found": found.get(pid) if found else None}
                             for pid, coin in pool_ids.items()}},
        "criteria": [{"n": n, "state": s, "note": note} for n, s, note in criteria_lines(st, p, end, status, criteria, old)],
        "footer": FOOTER,
    }
    return rep


def pool_ids_of(a):
    """Pool ids and the coin each pays: the parent (Kaspa testnet-10) and its merged-mined pools, as Miningcore names
    them ("<parent>-sedra", "<parent>-zkas")."""
    pid = getattr(a, "pool_id", "")
    if not pid:
        return {}
    return {pid: "KAS (testnet-10)", f"{pid}-sedra": "SDR (testnet)", f"{pid}-zkas": "ZKas (private test chain)"}


def load_corrections(path):
    """Dated corrections of reports already written, from the --criteria file: {"report_corrections": [{"report":
    "2026-12-04-12", "date": "2026-12-04", "text": "..."}]}. A report is never rewritten; a correction is added on top
    of it, visibly dated. Returns {report_id: {"date": ..., "text": ...}}."""
    if not path:
        return {}
    try:
        with open(path) as f:
            items = json.load(f).get("report_corrections", [])
    except (OSError, ValueError, AttributeError):
        return {}
    out = {}
    for c in items if isinstance(items, list) else []:
        if not isinstance(c, dict):
            continue
        rid, date, text = str(c.get("report", "")), str(c.get("date", "")), str(c.get("text", ""))
        if re.fullmatch(r"\d{4}-\d\d-\d\d-\d\d", rid) and re.fullmatch(r"\d{4}-\d\d-\d\d", date) and text:
            out[rid] = {"date": date, "text": text[:1000]}
    return out


def apply_corrections(out, corrections, ver=""):
    """Adds each correction to its report (JSON and page); everything else in the report stays as written."""
    d = os.path.join(out, DIR)
    for rid, c in corrections.items():
        path = os.path.join(d, rid + ".json")
        try:
            with open(path, encoding="utf-8") as f:
                rep = json.load(f)
        except (OSError, ValueError):
            continue
        if rep.get("correction") != c:
            rep["correction"] = c
            write(out, rep, ver)


def write(out, rep, ver=""):
    d = os.path.join(out, DIR)
    write_file(os.path.join(d, rep["id"] + ".json"), json.dumps(rep, indent=1))
    write_file(os.path.join(d, rep["id"] + ".html"), page(rep, ver))


def write_file(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def save(path, st):
    write_file(path, json.dumps(st))


def ids(out):
    d = os.path.join(out, DIR)
    return sorted((f[:-5] for f in os.listdir(d) if re.fullmatch(r"\d{4}-\d\d-\d\d-\d\d\.json", f)), reverse=True)


def latest(out):
    """The newest report (its JSON), or None."""
    d = os.path.join(out, DIR)
    if not os.path.isdir(d):
        return None
    for i in ids(out):
        try:
            with open(os.path.join(d, i + ".json"), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            continue
    return None


def num(v):
    return "-" if v is None else f"{v:,}"


def si(v, unit=""):
    if v is None:
        return "-"
    for p, n in ((1e15, "P"), (1e12, "T"), (1e9, "G"), (1e6, "M"), (1e3, "k")):
        if abs(v) >= p:
            return f"{v / p:.2f} {n}{unit}"
    return f"{v:.0f} {unit}".strip()


def mins(s):
    return f"{s // 60} min" if s < 7200 else f"{s / 3600:.1f} h"


def headline(rep):
    """Three short lines for the main page."""
    b = rep["blocks"]
    lines = [f"Corrected {rep['correction']['date']}: {rep['correction']['text']}"] if rep.get("correction") else []
    lines += [f"Phase at the end: {rep['phase_at_end']}."]
    lines += [e[1][0].upper() + e[1][1:] + "." for e in rep["events"][:3]]
    lines.append(f"{num(b.get('native', 0) + b.get('merged', 0))} blocks ({num(b.get('native', 0))} native, "
                 f"{num(b.get('merged', 0))} merged-mined); " + nodes_line(rep) + ".")
    problems = [c for c in rep["criteria"] if c["state"] == "problem seen"]
    lines.append(f"Problems seen: criteria {', '.join(str(c['n']) for c in problems)}." if problems
                 else "No problem seen in the pass criteria so far.")
    return lines


def nodes_line(rep):
    up = [n for n in rep["nodes"] if not n["old"]]
    if not up:
        return "no node data"
    bad = [n["node"] for n in up if n["agreement_misses"]]
    if bad:
        return f"upgraded node(s) {', '.join(bad)} disagreed about the chain"
    return "all upgraded nodes on one chain"


def correction_box(rep):
    c = rep.get("correction")
    if not c:
        return ""
    return (f'<div class="alert notice" id="correction"><b>Corrected {html.escape(c["date"])}:</b> '
            f'{html.escape(c["text"])} The rest of this report is unchanged, as written at the time.</div>')


def plain_list(items):
    return "".join(f"<li>{x}</li>" for x in items)


def page(rep, ver=""):
    e = html.escape
    b = rep["blocks"]
    per = rep["period"]
    title = f"Sedra testnet report · {utc(per['start'])} to {utc(per['end'])}"
    events = [f"{e(utc(t)[11:])}: {e(text)}" for t, text in rep["events"]] or ["Nothing special happened."]
    chain = [
        f"DAA score from {num(rep['daa']['start'])} to {num(rep['daa']['end'])}"
        + (f" (+{rep['daa']['end'] - rep['daa']['start']:,})" if rep['daa']['start'] is not None and rep['daa']['end'] is not None else "")
        + (f", on average {rep['daa_per_second']:.2f} per second (the target is 1)" if rep["daa_per_second"] else "") + ".",
        f"{num(b.get('native', 0) + b.get('merged', 0))} blocks: {num(b.get('native', 0))} native and "
        f"{num(b.get('merged', 0))} merged-mined." + (f" {num(rep['red_blocks'])} red (outside the main chain; "
                                                       f"normal in small numbers)." if rep["red_blocks"] else ""),
        f"Hashrate estimate on average: {si(rep['hashes_per_second_avg'], 'H/s')}.",
        (f"The chain paused: no new DAA score for {mins(rep['longest_stall_seconds'])} from "
         f"{e(utc(rep['stall_from']))}." if rep["longest_stall_seconds"] else
         "The chain kept moving (no pause of 10 minutes or more)."),
    ]
    node_items = []
    for n in rep["nodes"]:
        peers = (f", peers {n['peers_min']}-{n['peers_max']}" if n["peers_min"] is not None and n["peers_min"] != n["peers_max"]
                 else f", peers {n['peers_max']}" if n["peers_max"] is not None else "")
        if n["reference"]:
            chain_txt = "the reference the others are compared with"
        elif n["old"]:
            chain_txt = ("stopped following the chain; expected after the first merged-mined block"
                         if n["stopped_following"] else "follows the chain")
        else:
            chain_txt = ("on the same chain in every check" if not n["agreement_misses"] else
                         f"missed the chain in {n['agreement_misses']} of {n['agreement_checks']} checks (a problem)")
        kind = "old Go node, never upgraded" if n["old"] else "upgraded node"
        node_items.append(f"<b>{e(n['node'])}</b> ({kind}): reachable in {n['up_percent']:g}% of checks{e(peers)}; "
                          f"{e(chain_txt)}.")
    pool_items = []
    pl = rep["pool"]
    for pid, x in pl["by_pool"].items():
        parts = []
        if pl["shares_recorded"] and x.get("valid") is not None:
            reasons = ", ".join(f"{REASONS.get(r, split_name(r))}: {v:,}" for r, v in
                                sorted(x["reasons"].items(), key=lambda kv: -kv[1]) if v)
            parts.append(f"{x['valid']:,} shares accepted, {x['invalid'] or 0:,} rejected"
                         + (f" ({reasons})" if reasons else
                            " (this pool version does not report reasons)" if x.get("invalid") and x.get("reasons_unknown") else ""))
        if x.get("blocks_found") is not None:
            parts.append(f"{x['blocks_found']:,} blocks found")
        if parts:
            pool_items.append(f"<b>{e(x['coin'])}</b>: {e('; '.join(parts))}.")
    if not pl["shares_recorded"]:
        pool_items.append("Share counts are recorded from "
                          + (e(utc(pl["shares_since"])) if pl["shares_since"] else "the first sample of the pool")
                          + " on; this period has none.")
    elif pl["shares_since"] and pl["shares_since"] > rep["period"]["start"]:
        pool_items.append("Share counts cover only part of this period: they are recorded from "
                          + e(utc(pl["shares_since"])) + " on.")
    if any(x.get("blocks_found") for x in pl["by_pool"].values()):
        pool_items.append("These counts include every miner at the testnet pool, the operator's own test miners too; "
                          "they do not say how many people took part.")
    pool_items.append(f"Blocks with a Sedra merged-mining tag in their own coinbase after the ban start: "
                      f"{rep['sdm1_after_ban_start']} (must stay 0).")
    zk = rep["zkas_blocks"]
    if zk or rep["shared_parents"]:
        pool_items.append(f"ZKas test chain: {num(sum(zk.values()))} blocks; {num(rep['shared_parents'])} Kaspa blocks "
                          "gave both a Sedra and a ZKas block.")
    n_pay = rep["distinct_payout_addresses"]
    people = [("Blocks were paid to one address (not shown)." if n_pay == 1 else
               f"Blocks were paid to {num(n_pay)} different addresses (addresses not shown)."),
              ("One miner or pool tag in the blocks." if rep["distinct_coinbase_tags"] == 1 else
               f"{num(rep['distinct_coinbase_tags'])} different miner or pool tags in the blocks."
               if rep["distinct_coinbase_tags"] else "No block carried a miner or pool tag.")]
    peak = max((n["peers_max"] or 0 for n in rep["nodes"]), default=0)
    if peak:
        people.append(f"Most peers on one of our nodes: {peak} (this includes our own nodes).")
    crit = "".join(f'<li class="c-{c["state"].split()[0]}"><b>{c["n"]}.</b> <span class="st">{e(c["state"])}</span>'
                   f' · {e(c["note"])}</li>' for c in rep["criteria"])
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{e(title)} · TEST NETWORK</title>
<meta name="robots" content="index, nofollow">
<link rel="stylesheet" href="../status_assets/status.css{'?v=' + ver if ver else ''}">
</head><body class="report-page">
<header class="top"><div class="testnet-banner" role="note"><b>TESTNET</b> — test coins, no value.</div>
<div class="top-inner"><a class="brand" href="../"><span class="brand-text"><span class="brand-name">puddlepool.com</span>
<span class="brand-badge">Sedra testnet report</span></span></a>
<nav class="top-nav"><a href="../">Status</a><a href="./">All reports</a><a href="{e(rep['id'])}.json">JSON</a></nav></div></header>
<main class="report">
<h1>12-hour report</h1>
<p class="lead">{e(utc(per['start']))} to {e(utc(per['end']))} · phase at the end: <b>{e(rep['phase_at_end'])}</b></p>
{correction_box(rep)}<section class="panel"><h2>What happened</h2><ul>{plain_list(events)}</ul></section>
<section class="panel"><h2>The chain</h2><ul>{plain_list(chain)}</ul></section>
<section class="panel"><h2>Nodes</h2><ul>{plain_list(node_items) or '<li>No node data.</li>'}</ul></section>
<section class="panel"><h2>Pool</h2><ul>{plain_list(pool_items)}</ul></section>
<section class="panel"><h2>Who took part</h2><ul>{plain_list(people)}</ul></section>
<section class="panel"><h2>Pass criteria so far</h2>
<p class="muted small">"Looks fine so far" is not a pass: the verdict is the public report at the end.</p>
<ol class="report-crit">{crit}</ol></section>
</main>
<footer class="foot"><p><b>TEST NETWORK.</b> {e(FOOTER)}</p></footer>
</body></html>
"""


def split_name(name):
    return re.sub(r"(?<!^)(?=[A-Z])", " ", name).lower()


def write_index(out, ver=""):
    items = []
    d = os.path.join(out, DIR)
    for i in ids(out):
        try:
            with open(os.path.join(d, i + ".json"), encoding="utf-8") as f:
                rep = json.load(f)
        except (OSError, ValueError):
            continue
        p = rep["period"]
        problems = [str(c["n"]) for c in rep["criteria"] if c["state"] == "problem seen"]
        items.append(f'<li><a href="{html.escape(i)}.html">{html.escape(utc(p["start"]))} to {html.escape(utc(p["end"]))}</a>'
                     f' · {html.escape(rep["phase_at_end"])}'
                     f'{" · <b>problem seen: criteria " + ", ".join(problems) + "</b>" if problems else ""}'
                     f'{" · corrected " + html.escape(rep["correction"]["date"]) if rep.get("correction") else ""}</li>')
    body = "".join(items) or "<li>The first report is written at the next 00:00 or 12:00 UTC.</li>"
    write_file(os.path.join(d, "index.html"), f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Sedra testnet reports · TEST NETWORK</title>
<meta name="robots" content="index, nofollow">
<link rel="stylesheet" href="../status_assets/status.css{'?v=' + ver if ver else ''}">
</head><body class="report-page">
<header class="top"><div class="testnet-banner" role="note"><b>TESTNET</b> — test coins, no value.</div>
<div class="top-inner"><a class="brand" href="../"><span class="brand-text"><span class="brand-name">puddlepool.com</span>
<span class="brand-badge">Sedra testnet reports</span></span></a>
<nav class="top-nav"><a href="../">Status</a></nav></div></header>
<main class="report">
<h1>12-hour reports</h1>
<p class="lead">Written automatically from the monitor's data at 00:00 and 12:00 UTC, in plain words. Each has a JSON
file next to it with the same numbers.</p>
<section class="panel"><ul class="report-index">{body}</ul></section>
</main>
<footer class="foot"><p><b>TEST NETWORK.</b> {html.escape(FOOTER)}</p></footer>
</body></html>
""")
