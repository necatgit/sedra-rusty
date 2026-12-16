#!/usr/bin/env python3
"""SEDRA (#13): tests of the status page's "at the pool now" (pool_activity: no-miner notice, the operator's own test
miner told apart by its worker name, never an address) and of the rolling 24 h windows ("last 24 h" counted from the
state, not from a tail read that covers only a few hours).

Run: python3 -m unittest discover -s contrib/testnet/tests -v
"""
import csv
import http.server
import json
import os
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, ".."))
import fixtures  # noqa: E402
import status_page  # noqa: E402
from test_status_page import run_page  # noqa: E402

OWN_ADDR = "kaspatest:qqpoolownaddress0000"
OTHER_ADDR = "kaspatest:qqoutsideminer11111"


class FakePool:
    """The pool API parts the page reads: share counter, connected miners, miner list, per-miner workers."""

    def __init__(self, connected, workers, valid=100):
        self.connected, self.workers, self.valid, self.slow = connected, workers, valid, 0
        pool = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                path = self.path.split("?")[0]
                if path == "/metrics":
                    body = f'miningcore_valid_shares_total{{pool="p"}} {pool.valid}\n'
                elif path == "/api/pools":
                    body = json.dumps({"pools": [{"id": "p"}]})
                elif path == "/api/pools/p":
                    body = json.dumps({"pool": {"id": "p", "poolStats": {"connectedMiners": pool.connected}}})
                elif path == "/api/pools/p/miners":
                    body = json.dumps([{"miner": m, "hashrate": 1} for m in pool.workers])
                elif path.startswith("/api/pools/p/miners/") and path.endswith("/performance"):
                    addr = path.split("/")[5].replace("%3A", ":")
                    now = time.strftime("%Y-%m-%dT%H:00:00Z", time.gmtime())
                    body = json.dumps([{"created": "2026-01-01T00:00:00Z", "workers": {}},
                                       {"created": now, "workers": pool.workers.get(addr, {})}])
                elif path.startswith("/api/pools/p/miners/"):
                    time.sleep(pool.slow)  # the full miner page: 4-7 s on the real pool (2026-12-16)
                    body = "{}"
                else:
                    body = "[]"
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


class PoolNowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mon = os.path.join(self.tmp.name, "mon")
        self.www = os.path.join(self.tmp.name, "www")

    def tearDown(self):
        self.tmp.cleanup()

    def test_no_miner_connected_notice(self):
        fixtures.make(self.mon, "merged", step=50)
        pool = FakePool(0, {})
        try:
            s, page = run_page(self.mon, self.www, "--pool-api", pool.url, "--pool-id", "p")
        finally:
            pool.close()
        self.assertTrue(s["pool_now"]["idle"])
        self.assertIn('id="pool-idle"', page)
        self.assertIn("Merged mining is active, but no miner is connected to the pool right now", page)

    def test_no_notice_before_activation_or_without_pool(self):
        fixtures.make(self.mon, "ban", step=50)
        pool = FakePool(0, {})
        try:
            _, page = run_page(self.mon, self.www, "--pool-api", pool.url, "--pool-id", "p")
        finally:
            pool.close()
        self.assertNotIn('id="pool-idle"', page)  # nothing to merge-mine yet
        _, page = run_page(self.mon, self.www, "--pool-api", "http://127.0.0.1:9", "--pool-id", "p")
        self.assertNotIn('id="pool-idle"', page)  # unknown is not "nobody"
        self.assertNotIn('id="pool-miners"', page)

    def test_own_test_miner_is_labelled(self):
        fixtures.make(self.mon, "merged", step=50)
        pool = FakePool(2, {OWN_ADDR: {"operator": {"hashrate": 1.5e9}},
                            OTHER_ADDR: {"rig-of-someone": {"hashrate": 2e9}, "idle": {"hashrate": 0}}})
        try:
            s, page = run_page(self.mon, self.www, "--pool-api", pool.url, "--pool-id", "p")
        finally:
            pool.close()
        pn = s["pool_now"]
        self.assertFalse(pn["idle"])
        self.assertEqual((pn["own_workers"], pn["other_miners"]), (1, 1))
        self.assertEqual((pn["own_hashrate"], pn["other_hashrate"]), (1.5e9, 2e9))
        self.assertIn("2 miners connected: our own test miner, 1.50 GH/s; 1 other miner, 2.00 GH/s.", page)
        self.assertIn("worker .operator, .actcheck", page)
        self.assertNotIn('id="pool-idle"', page)
        with open(os.path.join(self.www, "status.json"), encoding="utf-8") as f:
            text = f.read()
        for out in (page, text):
            for secret in (OWN_ADDR, OTHER_ADDR, "rig-of-someone"):
                self.assertNotIn(secret, out)

    def test_only_own_miner_counts_as_no_outside_miner(self):
        fixtures.make(self.mon, "merged", step=50)
        pool = FakePool(1, {OWN_ADDR: {".Operator": {"hashrate": 1e9}}})
        try:
            s, page = run_page(self.mon, self.www, "--pool-api", pool.url, "--pool-id", "p")
        finally:
            pool.close()
        self.assertEqual((s["pool_now"]["own_workers"], s["pool_now"]["other_miners"]), (1, 0))
        self.assertIn("1 miner connected: our own test miner, 1.00 GH/s.", page)

    def test_quiet_pool_becomes_idle(self):
        pool = FakePool(1, {OTHER_ADDR: {"x": {"hashrate": 1e9}}}, valid=500)
        st = status_page.fresh_state()
        t = 1_796_100_000
        try:
            first = status_page.pool_activity(pool.url, "p", ("operator",), st, t)
            self.assertFalse(first["idle"])
            self.assertIsNone(first["last_share"])
            pool.valid = 510  # shares came in
            self.assertEqual(status_page.pool_activity(pool.url, "p", ("operator",), st, t + 60)["last_share"], t + 60)
            mid = status_page.pool_activity(pool.url, "p", ("operator",), st, t + 60 + status_page.POOL_IDLE - 1)
            self.assertFalse(mid["idle"])
            late = status_page.pool_activity(pool.url, "p", ("operator",), st, t + 60 + status_page.POOL_IDLE)
            self.assertTrue(late["idle"])  # connected, but no share for ten minutes
            pool.valid = 3  # the pool restarted: a lower counter is not a share
            self.assertEqual(status_page.pool_activity(pool.url, "p", ("operator",), st, t + 2000)["last_share"], t + 60)
        finally:
            pool.close()


class Window24hTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mon = os.path.join(self.tmp.name, "mon")
        self.www = os.path.join(self.tmp.name, "www")

    def tearDown(self):
        self.tmp.cleanup()

    def direct(self, name):
        day_ago = int(time.time()) - 86400
        with open(os.path.join(self.mon, name)) as f:
            rows = [r for r in csv.DictReader(f) if int(r["unix_time"]) >= day_ago]
        return {k: sum(1 for r in rows if r["kind"] == k) for k in ("native", "merged")}, rows

    def close(self, got, want):
        for k, v in want.items():
            self.assertLessEqual(abs(got.get(k, 0) - v), 3, (k, got, want))  # one-minute buckets at the edge

    def test_last_24h_beyond_the_tail_read(self):
        fixtures.make(self.mon, "merged", step=10, zkas=True)
        self.assertGreater(os.path.getsize(os.path.join(self.mon, "blocks.csv")), 4_000_000)  # more than the tail
        s, page = run_page(self.mon, self.www)
        want, rows = self.direct("blocks.csv")
        self.close(s["blocks_last_24h"], want)
        self.assertGreater(sum(s["blocks_last_24h"].values()), 8000)
        self.assertEqual(s["distinct_payout_scripts_last_24h"], len({r["payout_script"] for r in rows}))
        zwant, _ = self.direct("zkas_blocks.csv")
        self.close(s["zkas"]["blocks_last_24h"], zwant)
        with open(os.path.join(self.www, status_page.STATE)) as f:
            state = f.read()
        for r in rows[:50]:
            self.assertNotIn(r["payout_script"], state)  # digests only

    def test_old_state_is_filled_once(self):
        fixtures.make(self.mon, "merged", step=10, zkas=True)
        s1, _ = run_page(self.mon, self.www)
        path = os.path.join(self.www, status_page.STATE)
        with open(path) as f:
            st = json.load(f)
        for k in ("w24", "zw24", "w24_ready", "zw24_ready"):  # a state file from before the windows
            del st[k]
        with open(path, "w") as f:
            json.dump(st, f)
        s2, _ = run_page(self.mon, self.www)
        s3, _ = run_page(self.mon, self.www)
        for s in (s2, s3):
            self.close(s["blocks_last_24h"], s1["blocks_last_24h"])
            self.close(s["zkas"]["blocks_last_24h"], s1["zkas"]["blocks_last_24h"])


if __name__ == "__main__":
    unittest.main()
