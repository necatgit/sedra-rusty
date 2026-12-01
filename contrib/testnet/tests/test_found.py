#!/usr/bin/env python3
"""SEDRA (#13): tests of the status page's "Blocks found" list (status_page.found_blocks and its panel): one row per
piece of work, the Sedra, ZKas and pool Kaspa blocks of one share matched by the Kaspa parent.

Run: python3 -m unittest discover -s contrib/testnet/tests -v
"""
import http.server
import json
import os
import sys
import tempfile
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, ".."))
import fixtures  # noqa: E402
import status_page  # noqa: E402
from test_status_page import run_page  # noqa: E402

T = 1_796_100_000
MINER = "kaspatest:qq0secretminer0address"


def row(t, h, daa, kind, nonce, extra="0.2.0-testnet.1/sedra-testnet-pool"):
    return {"unix_time": str(t), "hash": h, "daa_score": str(daa), "kind": kind, "nonce": nonce, "red": "0",
            "extra_data": extra, "payout_script": "20" + "ab" * 32 + "ac"}


class GroupTest(unittest.TestCase):
    def test_one_row_per_piece_of_work(self):
        a, b, c, d = "aa" * 8, "bb" * 8, "cc" * 8, "dd" * 8
        sedra = [row(T + 10, "s1" * 32, 500, "merged", a), row(T + 20, "s2" * 32, 510, "merged", b),
                 row(T + 30, "s3" * 32, 520, "native", "0123456789abcdef"),
                 row(T - 9000, "s4" * 32, 100, "native", "fe" * 8)]  # before the window
        zkas = [row(T + 11, "z1" * 32, 90, "merged", a), row(T + 40, "z2" * 32, 95, "merged", c),
                row(T + 50, "z3" * 32, 96, "native", "0123456789abcdef")]  # same nonce as s3 but native: no match
        kas = [{"hash": a + "11" * 24, "height": 9000, "t": T + 9, "status": "confirmed"},
               {"hash": d + "22" * 24, "height": 9100, "t": T + 60, "status": "pending"}]
        f = status_page.found_blocks(sedra, zkas, kas, T)
        by = {r["label"]: r for r in f["rows"]}
        self.assertEqual(sorted(by), ["KAS", "KAS + SDR + ZKAS", "SDR merged", "SDR native", "ZKAS merged",
                                      "ZKAS native"])
        three = by["KAS + SDR + ZKAS"]
        self.assertTrue(three["rare"])
        self.assertEqual(three["t"], T + 9)
        self.assertEqual(three["parent"], a)
        self.assertEqual((three["sdr"]["daa"], three["zkas"]["daa"], three["kas"]["height"]), (500, 90, 9000))
        self.assertEqual(set(three["cats"]), {"all", "kas", "sdr-merged", "zkas", "shared"})
        self.assertEqual(by["SDR native"]["cats"], ["all", "sdr-native"])
        self.assertIsNone(by["SDR native"]["zkas"])
        self.assertEqual(f["counts"], {"all": 6, "sdr-merged": 2, "sdr-native": 1, "zkas": 3, "kas": 2, "shared": 1})
        self.assertEqual(f["rows"][0]["label"], "KAS")  # newest first
        # no payout script reaches the rows
        self.assertNotIn("abababab", json.dumps(f["rows"]))

    def test_rows_carry_the_blocks_own_time(self):
        # the monitor reads many blocks at once: unix_time is the same reading for all of them, the header time is not
        a = "aa" * 8
        reading = T + 100
        sedra = [row(reading, "s1" * 32, 500, "native", "00" * 8) | {"timestamp_ms": str((T + 10) * 1000)},
                 row(reading, "s2" * 32, 501, "merged", a) | {"timestamp_ms": str((T + 70) * 1000)}]
        kas = [{"hash": "bb" * 8 + "11" * 24, "height": 9000, "t": T + 40, "status": "confirmed"},
               {"hash": a + "22" * 24, "height": 9001, "t": T + 70, "status": "confirmed"}]
        f = status_page.found_blocks(sedra, [], kas, T)
        self.assertEqual([(r["label"], r["t"]) for r in f["rows"]],
                         [("KAS + SDR", T + 70), ("KAS", T + 40), ("SDR native", T + 10)])  # interleaved, not lumped

    def test_kas_newer_than_the_monitor_waits(self):
        a, b = "aa" * 8, "bb" * 8
        sedra = [row(T + 100, "s1" * 32, 500, "merged", a)]
        kas = [{"hash": a + "11" * 24, "height": 1, "t": T + 99, "status": "pending"},
               {"hash": b + "11" * 24, "height": 2, "t": T + 120, "status": "pending"}]  # its Sedra block not read yet
        f = status_page.found_blocks(sedra, [], kas, T, until=T + 100)
        self.assertEqual([r["label"] for r in f["rows"]], ["KAS + SDR"])
        self.assertEqual((f["waiting"], f["counts"]["kas"]), (1, 1))
        self.assertEqual(f["pairs"], {"sdr_merged": 1, "sdr_merged_with_kas": 1, "kas": 1, "kas_with_sdr": 1,
                                      "kas_with_zkas": 0})
        f = status_page.found_blocks(sedra, [], kas, T)  # without a limit every pool block is shown
        self.assertEqual((f["waiting"], f["counts"]["kas"]), (0, 2))

    def test_every_filter_keeps_rows(self):
        sedra = [row(T + i, f"{i:064x}", 1000 + i, "native", "00" * 8) for i in range(100)]
        sedra.append(row(T - 50, "e" * 64, 900, "merged", "ee" * 8))
        f = status_page.found_blocks(sedra, [], [], T - 100, top=5, per_cat=3)
        self.assertEqual(sum(1 for r in f["rows"] if r["top"]), 5)
        self.assertIn("SDR merged", [r["label"] for r in f["rows"]])  # older than the newest 5, still listed
        self.assertLessEqual(len(f["rows"]), 6)


class FakePool:
    """The testnet pool's block list: the parent's own Kaspa blocks, its aux blocks, and miner addresses that the page
    must never show."""

    def __init__(self, blocks):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/api/pools":
                    body = json.dumps({"pools": [{"id": "p"}, {"id": "p-sedra"}, {"id": "p-zkas"}]})
                elif self.path == "/metrics":
                    body = ""
                else:
                    body = json.dumps(blocks if "/blocks?page=0" in self.path else [])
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


class PanelTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mon = os.path.join(self.tmp.name, "mon")
        self.www = os.path.join(self.tmp.name, "www")

    def tearDown(self):
        self.tmp.cleanup()

    def test_kas_sdr_zkas_from_one_share(self):
        import datetime as dt
        fixtures.make(self.mon, "merged", step=20, zkas=True)
        with open(os.path.join(self.mon, "shared_parents.csv")) as f:
            last = f.readlines()[-1].strip().split(",")
        t, prefix = int(last[0]), last[1]
        created = dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        pool = FakePool([
            {"poolId": "p-zkas", "hash": prefix + "00" * 24, "created": created, "miner": MINER},
            {"poolId": "p", "blockHeight": 123456, "hash": prefix + "11" * 24, "status": "confirmed",
             "created": created, "miner": MINER},
        ])
        try:
            s, page = run_page(self.mon, self.www, "--pool-api", pool.url, "--pool-id", "p")
        finally:
            pool.close()
        f = s["blocks_found"]
        self.assertTrue(f["kas_known"])
        self.assertEqual(f["counts"]["kas"], 1)  # the ZKas aux entry of the parent's list is not a Kaspa block
        three = [r for r in f["rows"] if r["coins"] == ["kas", "sdr", "zkas"]]
        self.assertEqual(len(three), 1)
        self.assertEqual(three[0]["kas"]["height"], 123456)
        self.assertGreater(f["counts"]["shared"], 1)
        self.assertGreater(f["counts"]["sdr-native"], 0)
        self.assertIn('id="found"', page)
        self.assertIn("KAS + SDR + ZKAS", page)
        self.assertIn('class="found-row rare', page)
        self.assertIn("a Kaspa block is not needed", page)
        self.assertIn("all three</span>", page)
        self.assertNotIn(">rare<", page)
        # measured numbers, not a general claim (corrected twice on 2026-12-01)
        pr = f["pairs"]
        self.assertIn(f"{pr['sdr_merged_with_kas']:,} of {pr['sdr_merged']:,}", page)
        self.assertIn("merged-mined Sedra blocks were Kaspa blocks too", page)
        self.assertNotIn("about the same difficulty", page)
        for k in ("all", "sdr-merged", "sdr-native", "zkas", "kas", "shared"):
            self.assertIn(f'data-filter="{k}"', page)
        with open(os.path.join(self.www, "status.json"), encoding="utf-8") as fh:
            text = fh.read()
        for out in (page, text):
            self.assertNotIn(MINER, out)
        with open(os.path.join(self.mon, "blocks.csv")) as fh:
            scripts = {line.split(",")[9] for line in fh.readlines()[1:]}
        for sc in scripts:
            self.assertNotIn(sc, page)
            self.assertNotIn(sc, text)

    def test_without_the_pool(self):
        fixtures.make(self.mon, "ban", step=20, zkas=True)
        s, page = run_page(self.mon, self.www, "--pool-api", "http://127.0.0.1:9", "--pool-id", "p")
        f = s["blocks_found"]
        self.assertFalse(f["kas_known"])
        self.assertNotIn('data-filter="kas"', page)  # no KAS counter that could only say 0
        self.assertIn("could not read just now", page)
        self.assertNotIn('id="found-overlap"', page)  # no Kaspa blocks known: no share to measure
        self.assertEqual(f["counts"]["sdr-merged"], 0)  # before the activation: native Sedra and ZKas only
        self.assertGreater(f["counts"]["sdr-native"], 0)
        self.assertGreater(f["counts"]["zkas"], 0)


if __name__ == "__main__":
    unittest.main()
