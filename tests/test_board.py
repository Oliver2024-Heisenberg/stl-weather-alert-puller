"""Tests for board.py (Stage 4: dispatch board), README "Board freshness".

Run: python -m unittest discover -s tests -v
The 17 Dec feed test needs data/ (skipped without it); the others build their own DuckDB file.
"""

import contextlib
import io
import json
import os
import re
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import board  # noqa: E402
import decide  # noqa: E402
import job  # noqa: E402

REFRESHED = datetime(2026, 12, 17, 21, 0, tzinfo=timezone.utc)
SNAPSHOT_17 = ROOT / "data" / "nws_alerts_snapshot_2026-12-17.json"


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def decision(zone_id, decision="GO", until=None, kind="", alerts="", cautions=""):
    return {"zone_id": zone_id, "zone_name": f"Zone {zone_id}", "county": "Test County", "decision": decision,
            "hold_until_utc": iso(until) if until else "", "hold_until_type": kind,
            "holding_alerts": alerts, "caution_flags": cautions, "as_of_utc": iso(REFRESHED)}


def badges(page):
    return re.findall(r'<span class="badge">(\w+)</span>', page)


def banner_shown(page, element_id):
    m = re.search(rf'<[^>]*id="{element_id}"[^>]*>', page)
    return m is not None and " hidden" not in m.group(0)


def notes(page):
    return {m[0]: m[1] for m in re.findall(
        r'<td class="zone">([^<]+)</td>.*?<span class="note">([^<]*)</span>', page)}


class BoardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.db = self.dir / "zone_decisions.duckdb"
        self.out = self.dir / "board" / "index.html"
        rows = [
            decision("Z01", "HOLD", REFRESHED + timedelta(minutes=45), "ends",
                     f"Tornado Warning | urn:a | until {iso(REFRESHED + timedelta(minutes=45))} (ends)",
                     f"Tornado Watch | urn:w | until {iso(REFRESHED + timedelta(hours=3))} (ends)"),
            decision("Z02", "HOLD", REFRESHED + timedelta(minutes=20), "ends",
                     f"Tornado Warning | urn:b | until {iso(REFRESHED + timedelta(minutes=20))} (ends)"),
            decision("Z03", "HOLD", REFRESHED + timedelta(minutes=30), "re-check",
                     f"Tornado Warning | urn:c | until {iso(REFRESHED + timedelta(minutes=30))} (re-check)"),
            decision("Z04", "HOLD", None, "review", "Volcano Warning | urn:d | review"),
        ] + [decision(f"Z{i:02d}", cautions="Flood Advisory | urn:f | until 2026-12-17T23:15:00Z (ends)" if i == 5 else "")
             for i in range(5, 31)]
        job.replace_table(self.db, job.build_rows(rows, REFRESHED, 30), 30)

    def tearDown(self):
        self.tmp.cleanup()

    def build(self, minutes):
        b = board.build(self.db, self.out, REFRESHED + timedelta(minutes=minutes))
        return b, self.out.read_text(encoding="utf-8")

    # ------------------------------------------------------------ layout

    def test_hold_first_soonest_end_then_go(self):
        b, page = self.build(0)
        self.assertEqual([z.zone_id for z in b.zones[:4]], ["Z02", "Z03", "Z01", "Z04"])  # review (no end) last
        self.assertEqual([z.zone_id for z in b.zones[4:]], [f"Z{i:02d}" for i in range(5, 31)])
        self.assertEqual(badges(page), ["HOLD"] * 4 + ["GO"] * 26)
        self.assertEqual(re.findall(r'<td class="zone">([^<]+)</td>', page), [z.zone_id for z in b.zones])

    def test_times_in_utc_and_chicago_and_alerts_shown(self):
        _, page = self.build(0)
        self.assertIn("Thu 17 Dec 21:20 UTC", page)
        self.assertIn("Thu 17 Dec 3:20 PM CST", page)
        self.assertIn("Tornado Watch", page)            # caution flag on a HOLD zone
        self.assertIn("Volcano Warning", page)
        self.assertIn("no end time: review", page)
        self.assertIn("re-check", page)

    def test_self_contained(self):
        _, page = self.build(0)
        self.assertNotRegex(page, r"(?i)<link|src=|href=|https?://|@import")

    def test_reads_db_read_only(self):
        before = self.db.read_bytes(), os.stat(self.db).st_mtime_ns
        self.build(0)
        self.assertEqual((self.db.read_bytes(), os.stat(self.db).st_mtime_ns), before)

    def test_incomplete_table_keeps_old_page(self):
        self.build(0)
        old = self.out.read_text(encoding="utf-8")
        import duckdb
        con = duckdb.connect(str(self.db))
        con.execute("DELETE FROM zone_decisions WHERE zone_id = 'Z30'")
        con.close()
        with self.assertRaises(board.BoardError):
            self.build(5)
        self.assertEqual(self.out.read_text(encoding="utf-8"), old)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(board.main(["--db", str(self.db), "--out", str(self.out)]), 1)

    # ------------------------------------------------------------ freshness

    def test_60_minute_banner(self):
        b, page = self.build(60)
        self.assertFalse(b.stale)
        self.assertFalse(banner_shown(page, "stale"))
        b, page = self.build(61)
        self.assertTrue(b.stale)
        self.assertTrue(banner_shown(page, "stale"))
        self.assertIn("Board out of date: last complete pull at Thu 17 Dec 21:00 UTC", page)
        self.assertIn("1 h 01 min", page)
        self.assertEqual(badges(page).count("GO"), 26, "61 minutes: banner only, GO stays GO")

    def test_120_minute_rule_go_becomes_check(self):
        b, page = self.build(120)
        self.assertFalse(b.no_go)
        self.assertEqual(badges(page).count("GO"), 26)
        b, page = self.build(121)
        self.assertTrue(b.no_go)
        self.assertTrue(banner_shown(page, "stale"))
        self.assertTrue(banner_shown(page, "nogo"))
        self.assertEqual(badges(page), ["HOLD"] * 4 + ["CHECK"] * 26)
        self.assertNotIn("GO", [z.shown for z in b.zones])

    def test_ended_hold_does_not_flip_to_go(self):
        b, page = self.build(25)  # Z02 ended at +20 min; the others not yet
        z02 = next(z for z in b.zones if z.zone_id == "Z02")
        self.assertEqual((z02.decision, z02.shown), ("HOLD", "HOLD"))
        self.assertEqual(notes(page)["Z02"], "ended, confirm on next pull")
        self.assertEqual(notes(page)["Z01"], "")
        b, page = self.build(50)  # every timed hold has passed, re-check included
        self.assertEqual(badges(page)[:4], ["HOLD"] * 4)
        self.assertEqual(notes(page)["Z01"], "ended, confirm on next pull")
        self.assertEqual(notes(page)["Z03"], "re-check time passed, confirm on next pull")
        self.assertEqual(notes(page)["Z04"], "")
        b, page = self.build(200)  # even on stale data an ended hold is never GO / CHECK
        self.assertEqual(badges(page)[:4], ["HOLD"] * 4)

    def test_live_page_has_clock_script_fixed_page_says_so(self):
        board.build(self.db, self.out)  # real clock
        page = self.out.read_text(encoding="utf-8")
        self.assertIn('data-clock="live"', page)
        self.assertIn(f'data-refreshed="{int(REFRESHED.timestamp() * 1000)}"', page)
        self.assertIn("setInterval", page)
        _, page = self.build(0)
        self.assertIn('data-clock="fixed"', page)


@unittest.skipUnless(SNAPSHOT_17.exists() and decide.ROSTER_PATH.exists(), "data/ 17 Dec snapshot not present")
class Snapshot17Test(unittest.TestCase):
    """The 17 Dec feed through job.py's decision step (replay) and the board: 21 HOLD / 9 GO."""

    EXPECTED_HOLDS = {
        **{f"STL-Z{i:02d}": ("2026-12-17T21:45:00Z", "ends") for i in range(5, 13)},       # St. Louis County
        **{f"STL-Z{i:02d}": ("2026-12-17T21:45:00Z", "re-check") for i in range(13, 18)},  # St. Charles
        **{f"STL-Z{i:02d}": ("2026-12-17T21:20:00Z", "ends") for i in range(18, 21)},      # Jefferson
        **{f"STL-Z{i:02d}": ("2026-12-17T21:30:00Z", "ends") for i in range(25, 28)},      # Madison
        **{f"STL-Z{i:02d}": ("2026-12-17T21:40:00Z", "ends") for i in range(28, 30)},      # St. Clair
    }
    EXPECTED_GO_FLAGS = {
        **{z: "Tornado Watch" for z in ("STL-Z01", "STL-Z02", "STL-Z03", "STL-Z04", "STL-Z30")},
        "STL-Z21": "Flood Advisory", "STL-Z22": "Flood Advisory",
        "STL-Z24": "Special Weather Statement", "STL-Z23": "",
    }

    def test_21_hold_9_go(self):
        with tempfile.TemporaryDirectory() as tmp:
            db, out = Path(tmp) / "zd.duckdb", Path(tmp) / "index.html"
            env = {"ALERTS_FILE": str(SNAPSHOT_17), "ROSTER_PATH": str(decide.ROSTER_PATH),
                   "LOOKUP_PATH": str(decide.LOOKUP_PATH), "DB_PATH": str(db), "BOARD_PATH": str(out)}
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(job.main(env), 0)
            b = board.load(db)[0]
            page = out.read_text(encoding="utf-8")

        holds = {z.zone_id: (iso(z.hold_until), z.hold_type) for z in b if z.decision == "HOLD"}
        self.assertEqual(holds, self.EXPECTED_HOLDS)
        gos = {z.zone_id: "; ".join(a.event for a in z.cautions) for z in b if z.decision == "GO"}
        self.assertEqual(gos, self.EXPECTED_GO_FLAGS)
        self.assertEqual(badges(page), ["HOLD"] * 21 + ["GO"] * 9)
        order = re.findall(r'<td class="zone">([^<]+)</td>', page)
        self.assertEqual(order[:3], ["STL-Z18", "STL-Z19", "STL-Z20"])  # Jefferson ends first (21:20Z)
        self.assertFalse(banner_shown(page, "stale"))
        for outside in ("Crawford", "Butler", "Kansas"):
            self.assertNotIn(outside, page)

    def test_ignored_alerts(self):
        res = decide.run(decide.ROSTER_PATH, decide.LOOKUP_PATH, json.loads(SNAPSHOT_17.read_text(encoding="utf-8")))
        ignored = {r[2]: r[3] for r in res.ignored}
        self.assertEqual(ignored["Crawford, MO"], "outside our area")
        self.assertTrue(all(reason == "outside our area" for area, reason in ignored.items() if ", KS" in area))


if __name__ == "__main__":
    unittest.main()
