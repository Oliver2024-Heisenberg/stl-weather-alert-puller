"""Tests for decide.py (README "HOLD / GO rules").

Run: .venv\\Scripts\\python.exe -m unittest discover -s tests -v
"""

import csv
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import decide  # noqa: E402

NOW = "2026-11-30T21:05:00Z"

# Three-zone fixture: St. Louis County, Madison IL (lookup zone code differs from roster), Monroe IL.
ROSTER = [
    {"zone_id": "Z-A", "zone_name": "Kirkwood", "county_name": "St. Louis County", "county_fips": "29189",
     "nws_ugc_county_code": "MOC189", "nws_ugc_forecast_zone": "MOZ064"},
    {"zone_id": "Z-B", "zone_name": "Edwardsville", "county_name": "Madison County", "county_fips": "17119",
     "nws_ugc_county_code": "ILC119", "nws_ugc_forecast_zone": "ILZ099"},
    {"zone_id": "Z-C", "zone_name": "Waterloo", "county_name": "Monroe County", "county_fips": "17133",
     "nws_ugc_county_code": "ILC133", "nws_ugc_forecast_zone": "ILZ101"},
]
LOOKUP = [
    {"zone_id": "Z-A", "county_ugc": "MOC189", "same_code": "029189", "forecast_zone_ugc": "MOZ064"},
    {"zone_id": "Z-B", "county_ugc": "ILC119", "same_code": "017119", "forecast_zone_ugc": "ILZ059"},
    {"zone_id": "Z-C", "county_ugc": "ILC133", "same_code": "017133", "forecast_zone_ugc": "ILZ065"},
]


def alert(alert_id, event, ugc, same=(), *, message_type="Alert", status="Actual", refs=(),
          sent="2026-11-30T20:50:00Z", onset="2026-11-30T20:50:00Z", effective=None,
          ends="2026-11-30T22:00:00Z", expires="2026-11-30T22:00:00Z", vtec=None, area="somewhere"):
    params = {"VTEC": [vtec]} if vtec else {}
    return {"type": "Feature", "geometry": None, "properties": {
        "id": alert_id, "status": status, "messageType": message_type, "event": event, "areaDesc": area,
        "geocode": {"UGC": list(ugc), "SAME": list(same)}, "references": [{"identifier": r} for r in refs],
        "sent": sent, "onset": onset, "effective": effective or sent, "ends": ends, "expires": expires,
        "parameters": params}}


class DecideTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        d = Path(cls.tmp.name)
        cls.roster, cls.lookup = d / "roster.csv", d / "lookup.csv"
        for path, rows in ((cls.roster, ROSTER), (cls.lookup, LOOKUP)):
            with open(path, "w", newline="", encoding="utf-8") as fh:
                w = csv.DictWriter(fh, fieldnames=list(rows[0]))
                w.writeheader()
                w.writerows(rows)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def decide(self, *features):
        res = decide.run(self.roster, self.lookup, {"updated": NOW, "features": list(features)})
        self.assertEqual(len(res.decisions), 3)
        return res, {d["zone_id"]: d for d in res.decisions}

    def reasons(self, res):
        return {alert_id: reason for _, alert_id, _, reason in res.ignored}

    # --- required cases -------------------------------------------------

    def test_overlapping_warnings_latest_end_wins(self):
        _, z = self.decide(
            alert("W1", "Tornado Warning", ["ILC119"], ends="2026-11-30T21:30:00Z", expires="2026-11-30T21:30:00Z"),
            alert("W2", "Severe Thunderstorm Warning", ["ILC119"], ends="2026-11-30T22:15:00Z", expires="2026-11-30T22:15:00Z"),
        )
        b = z["Z-B"]
        self.assertEqual((b["decision"], b["hold_until_utc"], b["hold_until_type"]), ("HOLD", "2026-11-30T22:15:00Z", "ends"))
        self.assertIn("W1", b["holding_alerts"])
        self.assertIn("W2", b["holding_alerts"])
        self.assertEqual(z["Z-A"]["decision"], "GO")

    def test_ends_null_uses_expires_as_recheck(self):
        _, z = self.decide(alert("W1", "Tornado Warning", ["MOZ064"], ends=None, expires="2026-11-30T22:00:00Z"))
        a = z["Z-A"]
        self.assertEqual((a["decision"], a["hold_until_utc"], a["hold_until_type"]), ("HOLD", "2026-11-30T22:00:00Z", "re-check"))

    def test_recheck_time_passed_still_holds(self):
        # Rule 4: stays HOLD until a fresh pull shows the alert is gone.
        _, z = self.decide(alert("W1", "Tornado Warning", ["MOC189"], ends=None, expires="2026-11-30T21:00:00Z"))
        self.assertEqual((z["Z-A"]["decision"], z["Z-A"]["hold_until_type"]), ("HOLD", "re-check"))

    def test_ends_and_expires_null_is_review(self):
        _, z = self.decide(alert("W1", "Tornado Warning", ["MOC189"], ends=None, expires=None))
        a = z["Z-A"]
        self.assertEqual((a["decision"], a["hold_until_utc"], a["hold_until_type"]), ("HOLD", "", "review"))

    def test_unknown_event_is_hold_for_review(self):
        _, z = self.decide(alert("X1", "Dust Storm Warning", ["ILC133"], same=["017133"]))
        c = z["Z-C"]
        self.assertEqual((c["decision"], c["hold_until_utc"], c["hold_until_type"]), ("HOLD", "", "review"))
        self.assertIn("Dust Storm Warning | X1 | review", c["holding_alerts"])

    def test_update_replaces_older_alert(self):
        res, z = self.decide(
            alert("W1", "Tornado Warning", ["MOC189"], ends="2026-11-30T22:30:00Z", expires="2026-11-30T22:30:00Z"),
            alert("W2", "Tornado Warning", ["MOC189"], message_type="Update", refs=["W1"],
                  sent="2026-11-30T21:00:00Z", ends="2026-11-30T21:20:00Z", expires="2026-11-30T21:20:00Z"),
        )
        a = z["Z-A"]
        self.assertEqual((a["decision"], a["hold_until_utc"]), ("HOLD", "2026-11-30T21:20:00Z"))
        self.assertNotIn("W1", a["holding_alerts"])
        self.assertEqual(self.reasons(res)["W1"], "replaced or cancelled by a later message")

    def test_update_by_vtec_event_without_references(self):
        v = "/O.{}.KLSX.TO.W.0100.261130T2050Z-261130T{}Z/"
        _, z = self.decide(
            alert("W1", "Tornado Warning", ["MOC189"], ends=None, expires="2026-11-30T22:30:00Z", vtec=v.format("NEW", "2230")),
            alert("W2", "Tornado Warning", ["MOC189"], message_type="Update", sent="2026-11-30T21:00:00Z",
                  ends=None, expires="2026-11-30T22:30:00Z", vtec=v.format("CON", "2145")),
        )
        a = z["Z-A"]
        self.assertEqual((a["hold_until_utc"], a["hold_until_type"]), ("2026-11-30T21:45:00Z", "vtec"))
        self.assertNotIn("W1", a["holding_alerts"])

    def test_cancel_removes_alert(self):
        res, z = self.decide(
            alert("W1", "Tornado Warning", ["MOC189"]),
            alert("C1", "Tornado Warning", ["MOC189"], message_type="Cancel", refs=["W1"], sent="2026-11-30T21:00:00Z"),
        )
        self.assertEqual(z["Z-A"]["decision"], "GO")
        self.assertEqual(z["Z-A"]["holding_alerts"], "")
        self.assertEqual(self.reasons(res), {"W1": "replaced or cancelled by a later message", "C1": "Cancel message"})

    def test_out_of_area_county_ignored_even_if_areadesc_names_ours(self):
        res, z = self.decide(alert("P1", "Tornado Warning", ["MOC163", "ILC083"], same=["029163", "017083"],
                                   area="St. Louis, MO; Madison, IL"))
        self.assertTrue(all(d["decision"] == "GO" for d in z.values()))
        self.assertEqual(self.reasons(res)["P1"], "outside our area")
        self.assertEqual(res.unmatched, [])  # the alert matched none of our zones

    # --- other rules ----------------------------------------------------

    def test_watch_does_not_extend_hold(self):
        _, z = self.decide(
            alert("W1", "Tornado Warning", ["ILC119"], ends="2026-11-30T21:30:00Z", expires="2026-11-30T21:30:00Z"),
            alert("T1", "Tornado Watch", ["ILZ059"], ends="2026-12-01T02:00:00Z", expires="2026-12-01T02:00:00Z"),
        )
        b = z["Z-B"]
        self.assertEqual(b["hold_until_utc"], "2026-11-30T21:30:00Z")
        self.assertIn("Tornado Watch | T1", b["caution_flags"])

    def test_lookup_forecast_zone_matches_roster_zone_does_not(self):
        res, z = self.decide(
            alert("A1", "Wind Advisory", ["ILZ059"]),   # lookup code for Madison
            alert("A2", "Flood Advisory", ["ILZ099"]),  # roster-only code: must not match
        )
        self.assertIn("A1", z["Z-B"]["caution_flags"])
        self.assertNotIn("A2", z["Z-B"]["caution_flags"])
        self.assertEqual(self.reasons(res)["A2"], "outside our area")

    def test_outlook_expired_not_actual_not_started(self):
        res, z = self.decide(
            alert("O1", "Hazardous Weather Outlook", ["MOC189"], ends=None),
            alert("E1", "Tornado Warning", ["MOC189"], ends="2026-11-30T21:00:00Z", expires="2026-11-30T21:00:00Z"),
            alert("T1", "Tornado Warning", ["MOC189"], status="Test"),
            alert("F1", "Tornado Warning", ["MOC189"], onset="2026-11-30T23:00:00Z"),
        )
        self.assertEqual(z["Z-A"]["decision"], "GO")
        self.assertEqual(self.reasons(res), {"O1": "Outlook", "E1": "expired", "T1": "not Actual", "F1": "not started yet"})

    def test_times_converted_to_utc(self):
        _, z = self.decide(alert("W1", "Tornado Warning", ["MOC189"], onset="2026-11-30T14:50:00-06:00",
                                 ends="2026-11-30T16:15:00-06:00", expires="2026-11-30T16:15:00-06:00"))
        self.assertEqual(z["Z-A"]["hold_until_utc"], "2026-11-30T22:15:00Z")
        self.assertEqual(z["Z-A"]["as_of_utc"], NOW)

    def test_unmatched_ugc_listed_only_for_alerts_touching_our_zones(self):
        res, _ = self.decide(
            alert("W1", "Tornado Warning", ["ILC119", "ILC005"]),
            alert("P1", "Tornado Warning", ["MOC163"]),
        )
        self.assertEqual(res.unmatched, [("ILC005", "Tornado Warning", "W1")])

    def test_captured_at_used_when_no_updated(self):
        data = {"captured_at": "2026-11-30T21:40:12Z", "pages": [
            {"page": 1, "body": {"features": [alert("W1", "Tornado Warning", ["MOC189"])]}}]}
        res = decide.run(self.roster, self.lookup, data)
        self.assertEqual(res.decisions[0]["as_of_utc"], "2026-11-30T21:40:12Z")


SNAPSHOT = ROOT / "data" / "nws_alerts_snapshot_2026-11-30.json"


@unittest.skipUnless(SNAPSHOT.exists() and decide.ROSTER_PATH.exists(), "data/ snapshot not present")
class SnapshotTest(unittest.TestCase):
    def test_expected_snapshot_result(self):
        res = decide.run(decide.ROSTER_PATH, decide.LOOKUP_PATH, json.loads(SNAPSHOT.read_text(encoding="utf-8")))
        by_county = {}
        for d in res.decisions:
            by_county.setdefault(d["county"], set()).add((d["decision"], d["hold_until_utc"], d["hold_until_type"]))
        self.assertEqual(sum(d["decision"] == "HOLD" for d in res.decisions), 19)
        self.assertEqual(by_county["St. Louis County"], {("HOLD", "2026-11-30T21:30:00Z", "ends")})
        self.assertEqual(by_county["St. Charles County"], {("HOLD", "2026-11-30T21:45:00Z", "ends")})
        self.assertEqual(by_county["Jefferson County"], {("HOLD", "2026-11-30T22:00:00Z", "re-check")})
        self.assertEqual(by_county["Madison County"], {("HOLD", "2026-11-30T22:15:00Z", "ends")})
        gos = [d for d in res.decisions if d["decision"] == "GO"]
        self.assertEqual(len(gos), 11)
        self.assertTrue(all(d["caution_flags"] for d in gos))
        pike = [r for r in res.ignored if "Pike" in (r[2] or "")]
        self.assertEqual([r[3] for r in pike], ["outside our area"])


if __name__ == "__main__":
    unittest.main()
