#!/usr/bin/env python3
"""SEDRA (#13): tests of the 12-hour reports (contrib/testnet/reports.py) and the phase stepper of status_page.py.

Run: python3 -m unittest discover -s contrib/testnet/tests -v
"""
import json
import os
import re
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, ".."))
import fixtures  # noqa: E402
import reports  # noqa: E402
from test_status_page import run_page  # noqa: E402

H = 3600


def t(day, hour, minute=0):
    """Unix time of 2026-11-<day> <hour>:<minute> UTC."""
    import datetime as dt
    return int(dt.datetime(2026, 11, day, hour, minute, tzinfo=dt.timezone.utc).timestamp())


class PeriodTest(unittest.TestCase):
    def test_periods_end_at_00_and_12_utc(self):
        cs = t(27, 1)  # first period 01:00-12:00 is long enough on its own
        self.assertEqual(reports.period_end(t(27, 5), cs), t(27, 12))
        self.assertEqual(reports.period_end(t(27, 12), cs), t(28, 0))  # 12:00 sharp opens the next period
        self.assertEqual(reports.period_end(t(28, 23, 59), cs), t(29, 0))
        self.assertEqual(reports.period_id(t(29, 0)), "2026-11-29-00")

    def test_short_first_period_joins_the_next(self):
        cs = t(27, 10)  # the real start: 10:00-12:00 would be a two-hour report
        self.assertEqual(reports.period_end(t(27, 10, 30), cs), t(28, 0))
        self.assertEqual(reports.period_end(t(27, 13), cs), t(28, 0))
        self.assertEqual(reports.period_end(t(28, 1), cs), t(28, 12))


class PoolTest(unittest.TestCase):
    def test_metric_parsing(self):
        text = ('# TYPE miningcore_valid_shares_total counter\n'
                'miningcore_valid_shares_total{pool="kas-tn10-sdr-testnet"} 1234\n'
                'miningcore_valid_shares_total{pool="kas-tn10-sdr-testnet-sedra"} 99\n'
                'miningcore_invalid_shares_total{pool="kas-tn10-sdr-testnet"} 5\n')
        self.assertEqual(reports.metric(text, "miningcore_valid_shares_total", "kas-tn10-sdr-testnet"), 1234)
        self.assertEqual(reports.metric(text, "miningcore_valid_shares_total", "kas-tn10-sdr-testnet-sedra"), 99)
        self.assertEqual(reports.metric(text, "miningcore_invalid_shares_total", "kas-tn10-sdr-testnet"), 5)
        self.assertIsNone(reports.metric(text, "miningcore_invalid_shares_total", "other"))

    def test_counter_growth_survives_a_pool_restart(self):
        st, p = reports.fresh(), {"pool": {}}
        for valid, invalid, low in ((100, 2, 2), (150, 5, 4), (20, 1, 1), (60, 1, 1)):  # restart before the third
            reports.add_pool_sample(st, {"t": 0, "pools": {"x": {"valid": valid, "invalid": invalid,
                                                                  "reasons": {"LowDifficultyShare": low}}}}, p)
        # first sample is the baseline: +50, then the restart counts 20 as growth, then +40
        self.assertEqual(p["pool"]["x"]["valid"], 50 + 20 + 40)
        self.assertEqual(p["pool"]["x"]["invalid"], 3 + 1 + 0)
        self.assertEqual(p["pool"]["x"]["reasons"]["LowDifficultyShare"], 2 + 1 + 0)


class FakePoolTest(unittest.TestCase):
    """The pool API as the testnet pool answered on 2026-11-29: no invalid-share line while it is 0, no
    rejectReasons, and the parent's block list holding the ZKas aux pool's blocks too."""

    def setUp(self):
        import http.server
        import threading
        blocks = [
            {"poolId": "p-zkas", "created": "2026-11-27T19:18:10.43698Z"},
            {"poolId": "p", "created": "2026-11-27T19:18:10.421987Z"},
            {"poolId": "p", "created": "2026-11-27T13:00:00Z"},
            {"poolId": "p", "created": "2026-11-26T10:00:00Z"},
        ]

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/metrics":
                    body = 'miningcore_shares_total{pool="p"} 189\nminingcore_valid_shares_total{pool="p"} 189\n'
                elif self.path == "/api/pools":
                    body = json.dumps({"pools": [{"id": "p", "totalBlocks": 227}, {"id": "p-sedra"}, {"id": "p-zkas"}]})
                elif self.path.startswith("/api/pools/p/blocks?page=0"):
                    body = json.dumps(blocks)
                elif "/blocks?page=0" in self.path:
                    body = json.dumps([b for b in blocks if self.path.startswith(f"/api/pools/{b['poolId']}/")])
                else:
                    body = "[]"
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body.encode())

            def log_message(self, *args):
                pass

        self.srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.api = f"http://127.0.0.1:{self.srv.server_port}"

    def tearDown(self):
        self.srv.shutdown()

    def test_sample_and_blocks(self):
        ids = {"p": "KAS", "p-sedra": "SDR", "p-zkas": "ZKas"}
        s = reports.sample_pool(self.api, ids, 100)
        self.assertEqual(s["pools"]["p"], {"valid": 189, "invalid": 0, "reasons": None})
        self.assertEqual(s["pools"]["p-sedra"]["valid"], 0)
        found = reports.pool_blocks(self.api, list(ids), t(27, 12), t(28, 0))
        self.assertEqual(found, {"p": 2, "p-sedra": 0, "p-zkas": 1})  # 13:00 and 19:18; the ZKas block not as KAS
        self.assertIsNone(reports.sample_pool("http://127.0.0.1:9", ids, 100, timeout=1))


class ReportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mon = os.path.join(self.tmp.name, "mon")
        self.www = os.path.join(self.tmp.name, "www")

    def tearDown(self):
        self.tmp.cleanup()

    def reports(self):
        d = os.path.join(self.www, "reports")
        out = {}
        for f in sorted(os.listdir(d)):
            if f.endswith(".json"):
                with open(os.path.join(d, f)) as fh:
                    out[f[:-5]] = json.load(fh)
        return out

    def test_back_fill_every_ended_period(self):
        fixtures.make(self.mon, "ban", step=20)
        s, page = run_page(self.mon, self.www)
        reps = self.reports()
        self.assertGreaterEqual(len(reps), 5)  # about three days of history
        ends = [r["period"]["end"] for r in reps.values()]
        self.assertTrue(all(e % (12 * H) == 0 for e in ends))
        for a, b in zip(ends, ends[1:]):
            self.assertEqual(b - a, 12 * H)
        for r in reps.values():
            self.assertLessEqual(r["period"]["end"], s["data_time"])
            self.assertTrue(r["test_network"])
        # all blocks of the ended periods are counted once
        total = sum(sum(r["blocks"].values()) for r in reps.values())
        self.assertGreater(total, 0)
        # the ban start shows up as an event in exactly one report, and the criteria never give a verdict
        events = [e for r in reps.values() for _, e in r["events"] if "self-parent ban started" in e]
        self.assertEqual(len(events), 1)
        states = {c["state"] for r in reps.values() for c in r["criteria"]}
        self.assertLessEqual(states, {"waiting", "looks fine so far", "problem seen"})
        self.assertNotIn("problem seen", states)
        # the index, the main page card and the nav link
        with open(os.path.join(self.www, "reports", "index.html"), encoding="utf-8") as f:
            index = f.read()
        for i in reps:
            self.assertIn(f'href="{i}.html"', index)
        self.assertEqual(s["latest_report"]["id"], max(reps))
        self.assertIn("Latest 12-hour report", page)
        self.assertIn('href="reports/"', page)
        # a second run writes nothing twice and keeps the numbers
        run_page(self.mon, self.www)
        self.assertEqual(self.reports(), reps)

    def test_reports_keep_addresses_out(self):
        fixtures.make(self.mon, "merged", step=40)
        with open(os.path.join(self.mon, "blocks.csv")) as f:
            scripts = {line.split(",")[9] for line in f.readlines()[1:]}
        run_page(self.mon, self.www)
        d = os.path.join(self.www, "reports")
        for f in os.listdir(d):
            with open(os.path.join(d, f), encoding="utf-8") as fh:
                text = fh.read()
            for sc in scripts:
                self.assertNotIn(sc, text, f)
            self.assertIsNone(re.search(r"\b192\.168\.\d+\.\d+\b", text), f)
            if f.endswith(".html") and f != "index.html":
                self.assertIn("test coins have no value", text)
                self.assertIn("issue #13", text)
                self.assertIn("not a pass", text)

    def test_dated_correction_on_a_written_report(self):
        # 2026-12-04: report 2026-12-04-12 said "problem seen" because of a monitor artifact. A correction from the
        # --criteria file is added on top, dated; the report's own content stays as written.
        fixtures.make(self.mon, "merged", step=20)
        run_page(self.mon, self.www)
        reps = self.reports()
        rid = min(reps)
        crit = os.path.join(self.tmp.name, "criteria.json")
        with open(crit, "w") as f:
            json.dump({"report_corrections": [{"report": rid, "date": "2026-12-04", "text": "A <tool> fault."},
                                              {"report": "../etc", "date": "2026-12-04", "text": "ignored"}]}, f)
        s, _ = run_page(self.mon, self.www, "--criteria", crit)
        after = self.reports()
        self.assertEqual(after[rid]["correction"], {"date": "2026-12-04", "text": "A <tool> fault."})
        self.assertEqual({k: v for k, v in after[rid].items() if k != "correction"}, reps[rid])
        self.assertTrue(all("correction" not in r for i, r in after.items() if i != rid))
        d = os.path.join(self.www, "reports")
        with open(os.path.join(d, rid + ".html"), encoding="utf-8") as f:
            page = f.read()
        self.assertIn("<b>Corrected 2026-12-04:</b> A &lt;tool&gt; fault.", page)
        with open(os.path.join(d, "index.html"), encoding="utf-8") as f:
            self.assertIn("corrected 2026-12-04", f.read())
        if s["latest_report"]["id"] == rid:
            self.assertTrue(s["latest_report"]["summary"][0].startswith("Corrected 2026-12-04"))

    def test_activation_and_old_node_in_the_reports(self):
        info = fixtures.make(self.mon, "merged", step=20)
        run_page(self.mon, self.www)
        reps = self.reports()
        events = [e for r in reps.values() for _, e in r["events"]]
        self.assertTrue(any("merged mining activated" in e for e in events))
        self.assertTrue(any(f"first merged-mined Sedra block (DAA {info['first_merged']:,})" in e for e in events))
        old = [e for e in events if "old Go node old-go stopped" in e]
        self.assertEqual(len(old), 1)
        self.assertIn("expected after the first merged-mined block", old[0])
        last = reps[max(reps)]
        crit = {c["n"]: c for c in last["criteria"]}
        self.assertEqual(crit[3]["state"], "looks fine so far")
        self.assertEqual(crit[2]["state"], "looks fine so far")
        self.assertIn("of 14", crit[8]["note"])
        self.assertEqual(last["sdm1_after_ban_start"], 0)

    def test_partial_share_period_and_one_address(self):
        fixtures.make(self.mon, "ban", step=20)
        run_page(self.mon, self.www)
        rep = self.reports()[max(self.reports())]
        start = rep["period"]["start"]
        rep["pool"] = {"shares_recorded": True, "shares_since": start + 9 * H,
                       "by_pool": {"p": {"coin": "KAS", "valid": 0, "invalid": 0, "reasons": {},
                                         "reasons_unknown": True, "blocks_found": 0}}}
        rep["distinct_payout_addresses"] = 1
        text = reports.page(rep)
        self.assertIn("Share counts cover only part of this period", text)
        self.assertIn("Blocks were paid to one address (not shown).", text)
        self.assertNotIn("1 different address", text)
        # sampling started before the period: no partial note; several addresses keep the plural
        rep["pool"]["shares_since"] = start - H
        rep["distinct_payout_addresses"] = 3
        text = reports.page(rep)
        self.assertNotIn("cover only part", text)
        self.assertIn("Blocks were paid to 3 different addresses", text)


class StepperTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mon = os.path.join(self.tmp.name, "mon")
        self.www = os.path.join(self.tmp.name, "www")

    def tearDown(self):
        self.tmp.cleanup()

    def steps(self, page):
        box = page[page.index('<section class="stepper"'):]
        box = box[:box.index("</section>")]
        return re.findall(r'<li class="step (\w+)"', box), box

    def test_native(self):
        fixtures.make(self.mon, "native", step=200)
        _, page = run_page(self.mon, self.www)
        classes, box = self.steps(page)
        self.assertEqual(classes, ["now", "next", "next", "next", "next"])
        self.assertIn("DAA score 172,800", box)
        self.assertIn("DAA score 345,600", box)
        self.assertIn("estimated about", box)
        self.assertIn("activation + 14 days", box)

    def test_ban(self):
        fixtures.make(self.mon, "ban", step=200)
        s, page = run_page(self.mon, self.www)
        classes, box = self.steps(page)
        self.assertEqual(classes, ["done", "now", "next", "next", "next"])
        self.assertIn("reached " + reports.utc(s["ban_start_eta"]["unix"]), box)

    def test_merged(self):
        fixtures.make(self.mon, "merged", step=200)
        _, page = run_page(self.mon, self.www)
        classes, box = self.steps(page)
        self.assertEqual(classes, ["done", "done", "done", "now", "next"])
        self.assertIn("of 14 · earliest end", box)

    def test_before_the_start(self):
        fixtures.make(self.mon, "native", step=200)
        for f in ("blocks.csv", "network.csv", "agreement.csv"):
            with open(os.path.join(self.mon, f)) as fh:
                head = fh.readline()
            with open(os.path.join(self.mon, f), "w") as fh:
                fh.write(head)
        with open(os.path.join(self.mon, "nodes.csv")) as fh:
            lines = fh.readlines()
        with open(os.path.join(self.mon, "nodes.csv"), "w") as fh:
            fh.write(lines[0])
            for line in lines[1:]:
                cols = line.split(",")
                cols[4] = "0"
                fh.write(",".join(cols))
        _, page = run_page(self.mon, self.www, "--start-time", "2099-01-01T10:00:00Z")
        classes, box = self.steps(page)
        self.assertEqual(classes[0], "next")
        self.assertIn("starts 2099-01-01 10:00 UTC", box)


if __name__ == "__main__":
    unittest.main()
