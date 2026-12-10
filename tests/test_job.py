"""Tests for job.py (Stage 3): settings, log redaction, safe table replacement.

A local HTTP server stands in for api.weather.gov, so the real fetch path
(retries, pagination, cut-off bodies) runs. No network, no data/ folder needed.

Run: python -m unittest discover -s tests -v
"""

import contextlib
import csv
import io
import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import duckdb

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import job  # noqa: E402
import puller  # noqa: E402

LOOKUP = ROOT / "zone_code_lookup.csv"
UA = "(last-mile-data-eng, ops-test-contact@example.invalid)"
CONTACT = "ops-test-contact@example.invalid"


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def tornado_warning(ends):
    """Tornado Warning for St. Louis County (MOC189 / 029189), ending at `ends`."""
    now = datetime.now(timezone.utc)
    return {"type": "Feature", "geometry": None, "properties": {
        "id": "urn:test:tor1", "status": "Actual", "messageType": "Alert", "event": "Tornado Warning",
        "areaDesc": "St. Louis, MO", "sent": iso(now - timedelta(minutes=5)), "onset": iso(now - timedelta(minutes=5)),
        "effective": iso(now - timedelta(minutes=5)), "ends": iso(ends), "expires": iso(ends),
        "geocode": {"UGC": ["MOC189"], "SAME": ["029189"]}, "references": [], "parameters": {}}}


class FakeNWS(BaseHTTPRequestHandler):
    """Behaviour is set per test through the class attribute `mode`."""
    mode = "ok"
    features: list = []
    user_agents: list = []

    def log_message(self, *args):
        pass

    def send_json(self, body, status=200, length=None):
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/geo+json")
        self.send_header("Content-Length", str(length if length is not None else len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        FakeNWS.user_agents.append(self.headers.get("User-Agent"))
        base = f"http://{self.headers['Host']}"
        page1 = {"type": "FeatureCollection", "features": FakeNWS.features[:1],
                 "pagination": {"next": f"{base}/page2"}}
        page2 = {"type": "FeatureCollection", "features": FakeNWS.features[1:]}
        mode = FakeNWS.mode
        if self.path.startswith("/alerts/active"):
            if mode == "http500":
                return self.send_json({"title": "boom"}, status=500)
            if mode == "http403":
                return self.send_json({"title": "forbidden"}, status=403)
            if mode == "cutoff":  # promises more bytes than it sends, then closes
                raw = json.dumps(page1).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/geo+json")
                self.send_header("Content-Length", str(len(raw) + 500))
                self.end_headers()
                self.wfile.write(raw[: len(raw) // 2])
                self.close_connection = True
                return
            if mode == "truncated_json":  # complete transfer, but the JSON itself stops halfway
                raw = json.dumps(page1).encode()[:-20]
                self.send_response(200)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            if mode == "not_a_collection":
                return self.send_json({"type": "FeatureCollection"})
            if mode == "timeout":
                time.sleep(1.0)
            return self.send_json(page1)
        if self.path == "/page2":
            if mode == "missing_page":
                return self.send_json({"title": "Not Found"}, status=404)
            return self.send_json(page2)
        self.send_json({"title": "Not Found"}, status=404)


class JobTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeNWS)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.api_url = f"http://127.0.0.1:{cls.server.server_port}/alerts/active"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        # 30-zone roster built from the committed lookup (same columns as the real roster).
        self.roster = self.dir / "amazon_stl_delivery_zones.csv"
        with open(LOOKUP, newline="", encoding="utf-8") as fh:
            lookup = list(csv.DictReader(fh))
        with open(self.roster, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh, lineterminator="\n")
            w.writerow(["zone_id", "zone_name", "county_name", "county_fips", "nws_ugc_county_code", "nws_ugc_forecast_zone"])
            for r in lookup:
                w.writerow([r["zone_id"], f"Zone {r['zone_id']}", r["county_name"], r["same_code"][1:],
                            r["county_ugc"], r["roster_forecast_zone"]])
        os.chmod(self.roster, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)  # read-only, like the :ro mount
        self.roster_bytes = self.roster.read_bytes()
        self.db = self.dir / "zone_decisions.duckdb"
        self.board = self.dir / "board" / "index.html"
        FakeNWS.mode = "ok"
        ends = datetime.now(timezone.utc) + timedelta(hours=1)
        far = tornado_warning(ends)  # page 2: outside our area, so pagination is followed but nothing matches
        far["properties"].update(id="urn:test:far", geocode={"UGC": ["KSC001"], "SAME": ["020001"]})
        FakeNWS.features = [tornado_warning(ends), far]
        FakeNWS.user_agents = []
        # no real waiting between retries; short timeouts for the timeout case
        self.patches = [mock.patch.object(puller, "time", SimpleNamespace(sleep=lambda s: None)),
                        mock.patch.object(puller, "TIMEOUT", (2, 0.3))]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.assertEqual(self.roster.read_bytes(), self.roster_bytes, "roster must never be written")
        self.tmp.cleanup()

    def env(self, **extra):
        return {"NWS_USER_AGENT": UA, "ROSTER_PATH": str(self.roster), "DB_PATH": str(self.db),
                "LOOKUP_PATH": str(LOOKUP), "NWS_API_URL": self.api_url, "BOARD_PATH": str(self.board),
                **extra}

    def run_job(self, env):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = job.main(env)
        return code, out.getvalue()

    def table(self):
        con = duckdb.connect(str(self.db), read_only=True)
        try:
            con.execute("SET TimeZone = 'UTC'")
            return con.execute("SELECT * FROM zone_decisions ORDER BY zone_id").fetchall()
        finally:
            con.close()

    # ------------------------------------------------------------ settings and logs

    def test_missing_user_agent_exits_with_error(self):
        env = self.env()
        del env["NWS_USER_AGENT"]
        code, out = self.run_job(env)
        self.assertEqual(code, job.EXIT_CONFIG)
        self.assertIn("NWS_USER_AGENT is not set", out)
        self.assertFalse(self.db.exists())
        self.assertEqual(FakeNWS.user_agents, [], "must not call the API without a User-Agent")

    def test_blank_user_agent_exits_with_error(self):
        code, _ = self.run_job(self.env(NWS_USER_AGENT='  ""  '))
        self.assertEqual(code, job.EXIT_CONFIG)

    def test_user_agent_sent_as_is_and_quotes_from_env_file_dropped(self):
        code, _ = self.run_job(self.env(NWS_USER_AGENT=f'"{UA}"'))
        self.assertEqual(code, 0)
        self.assertTrue(FakeNWS.user_agents)
        self.assertTrue(all(ua == UA for ua in FakeNWS.user_agents))

    def test_contact_never_logged(self):
        for mode in ("ok", "http403", "http500"):
            FakeNWS.mode = mode
            _, out = self.run_job(self.env())
            self.assertNotIn(CONTACT, out, mode)
            self.assertIn("(last-mile-data-eng, <contact hidden>)", out)

    def test_redact_user_agent(self):
        self.assertEqual(job.redact_user_agent(UA), "(last-mile-data-eng, <contact hidden>)")
        self.assertEqual(job.redact_user_agent("someone@example.com"), "<hidden>")

    def test_log_times_are_utc(self):
        _, out = self.run_job(self.env())
        first = out.splitlines()[0].split()[0]
        stamp = datetime.strptime(first, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        self.assertLess(abs((datetime.now(timezone.utc) - stamp).total_seconds()), 120)

    # ------------------------------------------------------------ writes

    def test_two_runs_give_exactly_30_rows(self):
        self.assertEqual(self.run_job(self.env())[0], 0)
        first = self.table()
        self.assertEqual(self.run_job(self.env())[0], 0)
        second = self.table()
        for rows in (first, second):
            self.assertEqual(len(rows), 30)
            self.assertEqual(len({r[0] for r in rows}), 30)
        con = duckdb.connect(str(self.db), read_only=True)
        cols = [c[0] for c in con.execute("DESCRIBE zone_decisions").fetchall()]
        holds = con.execute("SELECT zone_id FROM zone_decisions WHERE decision = 'HOLD'").fetchall()
        con.close()
        self.assertEqual(cols, job.COLUMNS)
        self.assertTrue(holds, "the St. Louis County Tornado Warning should hold its zones")
        refreshed = second[0][job.COLUMNS.index("refreshed_at")]
        self.assertEqual(refreshed.utcoffset(), timedelta(0))
        self.assertGreaterEqual(refreshed, first[0][job.COLUMNS.index("refreshed_at")])

    def assert_failure_leaves_table(self, mode, expected_code=job.EXIT_PULL):
        self.assertEqual(self.run_job(self.env())[0], 0)
        before = self.table()
        FakeNWS.mode = mode
        code, out = self.run_job(self.env())
        self.assertEqual(code, expected_code, out)
        self.assertEqual(self.table(), before, f"{mode}: table or refreshed_at changed")

    def test_http_error_leaves_table(self):
        self.assert_failure_leaves_table("http403")

    def test_retries_exhausted_leaves_table(self):
        self.assert_failure_leaves_table("http500")

    def test_timeout_leaves_table(self):
        self.assert_failure_leaves_table("timeout")

    def test_cut_off_response_leaves_table(self):
        self.assert_failure_leaves_table("cutoff")

    def test_truncated_json_leaves_table(self):
        self.assert_failure_leaves_table("truncated_json")

    def test_missing_page_leaves_table(self):
        self.assert_failure_leaves_table("missing_page")

    def test_body_without_features_leaves_table(self):
        self.assert_failure_leaves_table("not_a_collection")

    def test_unreachable_api_leaves_table(self):
        self.assertEqual(self.run_job(self.env())[0], 0)
        before = self.table()
        code, _ = self.run_job(self.env(NWS_API_URL="http://127.0.0.1:9/alerts/active"))
        self.assertEqual(code, job.EXIT_PULL)
        self.assertEqual(self.table(), before)

    def test_first_run_failure_creates_no_table(self):
        FakeNWS.mode = "http500"
        code, _ = self.run_job(self.env())
        self.assertEqual(code, job.EXIT_PULL)
        self.assertFalse(self.db.exists())

    def test_incomplete_rows_rolled_back(self):
        self.assertEqual(self.run_job(self.env())[0], 0)
        before = self.table()
        good = [tuple(r) for r in before]
        with self.assertRaises(job.WriteFailed):
            job.build_rows([{"zone_id": "STL-Z01"}] * 30, datetime.now(timezone.utc), 30)
        # 29 rows reach the swap: the check inside the transaction rolls back
        with self.assertRaises(job.WriteFailed):
            job.replace_table(self.db, good[:29], 30)
        # a duplicate zone fails in staging, before the old table is touched
        with self.assertRaises(duckdb.Error):
            job.replace_table(self.db, good[:29] + [good[0]], 30)
        self.assertEqual(self.table(), before)

    def test_db_path_cannot_be_roster(self):
        code, _ = self.run_job(self.env(DB_PATH=str(self.roster)))
        self.assertEqual(code, job.EXIT_CONFIG)

    # ------------------------------------------------------------ dispatch board (Stage 4)

    def test_successful_run_rebuilds_board(self):
        code, out = self.run_job(self.env())
        self.assertEqual(code, 0, out)
        page = self.board.read_text(encoding="utf-8")
        self.assertIn('data-clock="live"', page)
        self.assertEqual(page.count('<span class="badge">HOLD</span>'), 8)  # St. Louis County
        self.assertEqual(page.count('<span class="badge">GO</span>'), 22)
        self.assertIn("board", out)
        self.assertNotIn(CONTACT, page)

    def test_failed_pull_rebuilds_board_from_unchanged_table(self):
        self.assertEqual(self.run_job(self.env())[0], 0)
        before = self.table()
        self.board.unlink()
        FakeNWS.mode = "http500"
        code, _ = self.run_job(self.env())
        self.assertEqual(code, job.EXIT_PULL)
        self.assertEqual(self.table(), before)
        self.assertTrue(self.board.exists(), "board rebuilt from the previous table, so its age keeps moving")

    def test_board_failure_after_write_exits_4(self):
        self.board.mkdir(parents=True)  # BOARD_PATH is a folder: the page can't be written
        code, out = self.run_job(self.env())
        self.assertEqual(code, job.EXIT_BOARD, out)
        self.assertEqual(len(self.table()), 30, "the table is still written")

    def test_board_path_cannot_be_db_or_roster(self):
        for bad in (self.db, self.roster):
            code, _ = self.run_job(self.env(BOARD_PATH=str(bad)))
            self.assertEqual(code, job.EXIT_CONFIG)

    def test_replay_file_needs_no_user_agent_and_fixes_clock(self):
        now = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(days=3)
        alerts = self.dir / "alerts.json"
        alerts.write_text(json.dumps({"updated": iso(now), "features": [tornado_warning(now + timedelta(hours=1))]}))
        env = self.env(ALERTS_FILE=str(alerts))
        del env["NWS_USER_AGENT"]
        code, out = self.run_job(env)
        self.assertEqual(code, 0, out)
        self.assertEqual(FakeNWS.user_agents, [], "a replay never calls the API")
        rows = self.table()
        self.assertEqual(len(rows), 30)
        self.assertEqual(rows[0][job.COLUMNS.index("refreshed_at")], now)
        self.assertIn('data-clock="fixed"', self.board.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
