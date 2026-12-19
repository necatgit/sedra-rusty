#!/usr/bin/env python3
"""SEDRA (#13): tests of outside participation (criterion 7) and of the block view: pool miners told apart by address,
payout addresses and seed peers counted without publishing any of them, the pool's fast performance endpoint instead
of the slow miner page, Kaspa explorer links and blocks.html.

Run: python3 -m unittest discover -s contrib/testnet/tests -v
"""
import datetime as dt
import json
import os
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, ".."))
import fixtures  # noqa: E402
import status_page  # noqa: E402
from test_found import FakePool as BlocksPool  # noqa: E402
from test_pool_now import FakePool  # noqa: E402
from test_status_page import run_page  # noqa: E402

OWN_ADDR = "kaspatest:qqpoolownaddress0000"
OUT_ADDR = "kaspatest:qqoutsideminer11111"
OUTSIDE_IP = "203.0.113.9"


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


class PoolNowTest(unittest.TestCase):
    def test_slow_miner_page_is_not_needed(self):
        # 2026-12-16: /miners/{addr} took 4-7 s on the testnet pool, the page's timeout is 3 s, so "at the pool now"
        # was missing; the workers come from /miners/{addr}/performance instead
        pool = FakePool(2, {OWN_ADDR: {"operator": {"hashrate": 5e5}}, OUT_ADDR: {"rig": {"hashrate": 7e5}}})
        pool.slow = 5
        try:
            st = status_page.fresh_state()
            t0 = time.monotonic()
            pn = status_page.pool_activity(pool.url, "p", ("operator",), st, int(time.time()))
            self.assertLess(time.monotonic() - t0, 3)
        finally:
            pool.close()
        self.assertIsNotNone(pn)
        self.assertEqual((pn["own_workers"], pn["other_miners"]), (1, 1))

    def test_own_by_address_not_by_worker_name(self):
        # an outside miner may call its worker "operator"; with --own addresses the address decides
        pool = FakePool(2, {OWN_ADDR: {"rig7": {"hashrate": 5e5}}, OUT_ADDR: {"operator": {"hashrate": 7e5}}})
        try:
            st = status_page.fresh_state()
            pn = status_page.pool_activity(pool.url, "p", ("operator",), st, 1_000, own_addresses=frozenset({OWN_ADDR}))
        finally:
            pool.close()
        self.assertEqual((pn["own_workers"], pn["other_miners"]), (1, 1))
        self.assertEqual(list(st["pool_out"]), [status_page.digest(OUT_ADDR)])
        self.assertNotIn(OUT_ADDR, json.dumps(st))

    def test_old_hourly_bucket_is_not_now(self):
        pool = FakePool(1, {OUT_ADDR: {"rig": {"hashrate": 7e5}}})
        try:
            st = status_page.fresh_state()
            later = int(time.time()) + status_page.PERF_MAX_AGE + 3600
            pn = status_page.pool_activity(pool.url, "p", (), st, later)
        finally:
            pool.close()
        self.assertEqual(pn["other_miners"], 0)


class ParticipationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mon = os.path.join(self.tmp.name, "mon")
        self.www = os.path.join(self.tmp.name, "www")
        fixtures.make(self.mon, "merged", step=50)
        self.now = int(time.time())
        lines = read(os.path.join(self.mon, "blocks.csv")).splitlines()[1:]
        self.scripts = sorted({ln.split(",")[9] for ln in lines})

    def tearDown(self):
        self.tmp.cleanup()

    def own_file(self, scripts):
        path = os.path.join(self.tmp.name, "own.json")
        with open(path, "w") as f:
            json.dump({"workers": ["rig7"], "addresses": [OWN_ADDR], "scripts": scripts}, f)
        return path

    def write_peers(self, rows):
        with open(os.path.join(self.mon, "peers.csv"), "w") as f:
            f.write(status_page_peers_header() + "\n")
            for r in rows:
                f.write(r + "\n")

    def test_counts_without_addresses_or_ips(self):
        n = self.now - 30
        self.write_peers([f"{n - 2 * 86400},seed1,1,1,1,0,aaaaaaaaaaaa,/kaspad:1.0.1/",
                          f"{n},seed1,2,1,1,0,bbbbbbbbbbbb,/kaspad:1.0.1/",
                          f"{n},seed2,2,0,1,0,bbbbbbbbbbbb,/kaspad:1.0.1/"])
        own = self.own_file(self.scripts[:2])
        pool = FakePool(3, {OWN_ADDR: {"rig7": {"hashrate": 5e5}}, OUT_ADDR: {"x": {"hashrate": 7e5}}})
        try:
            s, page = run_page(self.mon, self.www, "--pool-api", pool.url, "--pool-id", "p", "--own", own)
        finally:
            pool.close()
        p = s["participation"]
        self.assertEqual((p["pool"]["outside_now"], p["pool"]["outside_all"], p["pool"]["connected_now"]), (1, 1, 3))
        self.assertEqual(p["payouts"]["own_all"], 2)
        self.assertEqual(p["payouts"]["outside_all"], len(self.scripts) - 2)
        self.assertEqual(p["peers"]["now"], {"seed1": 1, "seed2": 1})
        self.assertEqual((p["peers"]["outside_24h"], p["peers"]["outside_all"]), (1, 2))
        self.assertEqual(p["peers"]["first_outside"], n - 2 * 86400)
        self.assertIn('id="participation"', page)
        self.assertIn(".rig7", page)
        self.assertIn(".rig7b", page)
        text = read(os.path.join(self.www, "status.json"))
        for out in (page, text, read(os.path.join(self.www, status_page.BLOCKS_PAGE))):
            for secret in [OWN_ADDR, OUT_ADDR, OUTSIDE_IP, "aaaaaaaaaaaa", *self.scripts]:
                self.assertNotIn(secret, out)

    def test_payouts_since_chain_start_from_an_older_state(self):
        # a state file from before the payout counters: the rows before its offset are read once, none twice
        run_page(self.mon, self.www)
        state = os.path.join(self.www, status_page.STATE)
        st = json.loads(read(state))
        st["scripts"], st["scripts_ready"] = {}, False
        with open(state, "w") as f:
            json.dump(st, f)
        s, _ = run_page(self.mon, self.www)
        n_rows = len(read(os.path.join(self.mon, "blocks.csv")).splitlines()) - 1
        st = json.loads(read(state))
        self.assertEqual(sum(v[2] for v in st["scripts"].values()), n_rows)
        self.assertEqual(s["participation"]["payouts"]["outside_all"], len(self.scripts))


def status_page_peers_header():
    return "unix_time,node,inbound,outbound,outside_inbound,outside_outbound,outside_keys,outside_agents"


class BlockViewTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mon = os.path.join(self.tmp.name, "mon")
        self.www = os.path.join(self.tmp.name, "www")

    def tearDown(self):
        self.tmp.cleanup()

    def test_every_listed_row_has_details_and_a_day_of_history(self):
        # 2026-12-16: Nec clicked a three-coin row whose Sedra block was no longer in blocks.html (it kept only the
        # monitor's newest Sedra blocks) and the ZKas side was not shown at all
        fixtures.make(self.mon, "merged", step=20, zkas=True)
        rows = [ln.split(",") for ln in read(os.path.join(self.mon, "blocks.csv")).splitlines()[1:]]
        t, prefix, sdr_hash, zkas_hash = read(os.path.join(self.mon, "shared_parents.csv")).splitlines()[-1].split(",")
        sdr = next(r for r in rows if r[1] == sdr_hash)
        native = [r for r in rows if r[5] == "native"][-1]
        kas_hash = prefix + "11" * 24
        created = dt.datetime.fromtimestamp(int(t), dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        sdm1, zkm1 = "SDM1mJyoGltLQmnLUdTbRjMvGbr_WdiqoLNfTONVPncyMLk", "ZKM1" + "ff794f13" * 8
        with open(os.path.join(self.mon, "recent_blocks.json"), "w") as f:
            json.dump([{"hash": sdr_hash, "parents": ["ee" * 32], "commitment": sdm1,
                        "coinbase_outputs": [{"script": sdr[9], "value": 50_000_000_000}]},
                       {"hash": native[1], "parents": ["dd" * 32], "commitment": None,
                        "coinbase_outputs": [{"script": native[9], "value": 50_000_000_000}]}], f)
        with open(os.path.join(self.mon, "zkas_recent_blocks.json"), "w") as f:
            json.dump([{"hash": zkas_hash, "parents": [], "commitment": zkm1, "coinbase_outputs": []}], f)
        pool = BlocksPool([{"poolId": "p", "blockHeight": 7, "hash": kas_hash, "status": "confirmed",
                            "created": created}])
        try:
            s, page = run_page(self.mon, self.www, "--pool-api", pool.url, "--pool-id", "p", "--own", self.own(sdr[9]))
        finally:
            pool.close()
        self.assertIn(f'href="{status_page.KAS_EXPLORER}{kas_hash}"', page)
        self.assertIn("not a Kaspa block, so no Kaspa\nexplorer has it", page)
        self.assertIn(f'href="{status_page.BLOCKS_PAGE}#p{prefix}"', page)
        view = read(os.path.join(self.www, status_page.BLOCKS_PAGE))
        listed = s["blocks_found"]["rows"]
        for r in listed:  # every row of the list is in the block view
            self.assertIn(f'id="{r["id"]}"', view)
        self.assertEqual(view.count('<section class="panel block"'), len(listed))
        for text in (sdm1, sdm1.encode().hex(), zkm1, zkas_hash, kas_hash, f"{status_page.KAS_API}{kas_hash}",
                     'id="how"', "blocks.js", "500.00000000 SDR · ours"):
            self.assertIn(text, view)
        for r in rows:
            self.assertNotIn(r[9], view)  # payout scripts are never listed
        # the history: one file per hour, every row with a Kaspa parent, the commitments as in the payload
        hist = os.path.join(self.www, status_page.HISTORY)
        index = json.loads(read(os.path.join(hist, "index.json")))
        self.assertTrue(index)
        hour = dt.datetime.fromtimestamp(int(t), dt.timezone.utc).strftime("%Y-%m-%dT%H")
        rec = next(r for r in json.loads(read(os.path.join(hist, hour + ".json"))) if r["p"] == prefix)
        self.assertEqual((rec["kas"]["hash"], rec["sdr"]["c"], rec["zkas"]["c"]), (kas_hash, sdm1, zkm1))
        # a later run no longer has the details (monitor window passed, pool list shorter): the history keeps them
        os.remove(os.path.join(self.mon, "recent_blocks.json"))
        os.remove(os.path.join(self.mon, "zkas_recent_blocks.json"))
        old = os.path.join(hist, "2000-01-01T00.json")
        with open(old, "w") as f:
            f.write("[]")
        run_page(self.mon, self.www)
        rec = next(r for r in json.loads(read(os.path.join(hist, hour + ".json"))) if r["p"] == prefix)
        self.assertEqual((rec["kas"]["hash"], rec["sdr"]["c"], rec["zkas"]["c"]), (kas_hash, sdm1, zkm1))
        self.assertFalse(os.path.exists(old))  # older than a day: deleted
        self.assertNotIn("2000-01-01T00", read(os.path.join(hist, "index.json")))

    def own(self, script):
        path = os.path.join(self.tmp.name, "own.json")
        with open(path, "w") as f:
            json.dump({"scripts": [script]}, f)
        return path


class PagedPool:
    """The pool's block list in pages of 100, newest first, the parent's Kaspa blocks between its aux entries; counts
    the pages asked for."""

    def __init__(self, blocks):
        import http.server
        import threading
        self.blocks, self.pages = blocks, []
        pool = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                page = int(self.path.split("page=")[1].split("&")[0])
                pool.pages.append(page)
                body = json.dumps(pool.blocks[page * 100:(page + 1) * 100])
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body.encode())

            def log_message(self, *args):
                pass

        self.srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_port}"

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class KasBlocksTest(unittest.TestCase):
    def test_all_kaspa_blocks_of_the_window_incrementally(self):
        # 2026-12-16: 44,159 Kaspa blocks a day; 20 pages of 100 (aux entries included) covered about 23 minutes of the
        # 3 h window, so most rows had no Kaspa block and the counts were too low
        now = 1_800_000_000

        def entry(i, pid="p", status="confirmed"):
            t = now - i  # one entry a second, newest first
            created = dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            return {"poolId": pid, "hash": "%064x" % i, "blockHeight": i, "created": created, "status": status}

        blocks = [entry(i, "p" if i % 3 == 0 else "p-sedra") for i in range(9000)]  # 3,000 Kaspa blocks in 2.5 h
        pool = PagedPool(blocks)
        try:
            st = status_page.fresh_state()
            got = status_page.pool_parent_blocks(pool.url, "p", now - 3 * 3600, st)
            self.assertEqual(len(got), 3000)
            self.assertGreater(max(pool.pages), 20)
            # later: 300 new entries, and a block 20 min old was orphaned meanwhile
            pool.blocks = [entry(i) for i in range(-300, 0) if i % 3 == 0] + blocks
            pool.blocks = [dict(b, poolId="p", status="orphaned") if b["hash"] == "%064x" % 1200 else b for b in pool.blocks]
            pool.pages.clear()
            got = status_page.pool_parent_blocks(pool.url, "p", now - 3 * 3600, st)
        finally:
            pool.close()
        self.assertEqual(len(got), 3100)
        self.assertLessEqual(max(pool.pages), 25)  # only back to 30 min before the newest known block
        self.assertEqual({b["status"] for b in got if b["hash"] == "%064x" % 1200}, {"orphaned"})


class AssetsTest(unittest.TestCase):
    def test_backups_and_examples_are_not_published(self):
        # 2026-12-16: the operator's backups next to the installed assets (status.css.bak-0adea9f, ...) were copied to
        # the web directory and published
        with tempfile.TemporaryDirectory() as tmp:
            src, out = os.path.join(tmp, "src"), os.path.join(tmp, "out")
            os.makedirs(src)
            for name in ("status.css", "status.css.bak-0adea9f", "status.js.bak", "own.example.json", ".hidden"):
                with open(os.path.join(src, name), "w") as f:
                    f.write(name)
            v1 = status_page.copy_assets(out, src)
            self.assertEqual(os.listdir(os.path.join(out, status_page.ASSETS)), ["status.css"])
            with open(os.path.join(src, "status.css.bak-ffffff"), "w") as f:
                f.write("a new backup")
            self.assertEqual(status_page.copy_assets(out, src), v1)  # a backup does not change the ?v= hash


if __name__ == "__main__":
    unittest.main()
