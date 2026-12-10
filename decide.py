"""Stage 2: HOLD / GO decision for each delivery zone.

Applies the "HOLD / GO rules" in README.md to an NWS alerts file, using
DuckDB, and writes zone_decisions.csv (one row per roster zone).
Time rules follow NWS_API_NOTES.md section 6.

Usage:
    python decide.py                                       # default snapshot
    python decide.py --alerts data/nws_alerts_capture.json
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parent
ROSTER_PATH = ROOT / "data" / "zone_roster.csv"
LOOKUP_PATH = ROOT / "zone_code_lookup.csv"
DEFAULT_ALERTS = ROOT / "data" / "nws_alerts_snapshot_2026-11-30.json"
OUTPUT_PATH = ROOT / "zone_decisions.csv"
EXPECTED_ZONES = 30

# README "HOLD / GO rules", rule 3. Any event not listed here: HOLD for review.
HOLD_EVENTS = [
    "Tornado Warning", "Severe Thunderstorm Warning", "Flash Flood Warning", "Extreme Wind Warning",
    "High Wind Warning", "Ice Storm Warning", "Blizzard Warning",
]
CAUTION_EVENTS = [
    "Tornado Watch", "Severe Thunderstorm Watch", "Wind Advisory", "Flood Advisory", "Special Weather Statement",
]
IGNORED_EVENTS = ["Hazardous Weather Outlook"]

OUTPUT_COLUMNS = [
    "zone_id", "zone_name", "county", "decision", "hold_until_utc", "hold_until_type",
    "holding_alerts", "caution_flags", "as_of_utc",
]

VTEC_RE = re.compile(
    r"/[OTEX]\.(?P<action>[A-Z]{3})\.(?P<office>[A-Z]{4})\.(?P<phen>[A-Z]{2})\.(?P<sig>[A-Z])"
    r"\.(?P<etn>\d{4})\.(?P<begin>\d{6}T\d{4}Z)-(?P<end>\d{6}T\d{4}Z)/"
)
VTEC_ZERO = "000000T0000Z"


@dataclass
class Result:
    now: datetime
    decisions: list[dict]
    ignored: list[tuple[str, str, str, str]]   # (event, alert_id, area, reason)
    unmatched: list[tuple[str, str, str]]      # (ugc, event, alert_id)


# ---------------------------------------------------------------- parsing

def to_utc(value: str | None) -> datetime | None:
    """ISO time with offset -> naive UTC datetime (DuckDB TIMESTAMP)."""
    if not value:
        return None
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError(f"time without UTC offset: {value!r}")
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


def vtec_info(props: dict) -> tuple[datetime | None, str | None, bool]:
    """(latest non-zero VTEC end, VTEC event key, all actions are CAN/EXP)."""
    records = [m for v in (props.get("parameters") or {}).get("VTEC") or [] if (m := VTEC_RE.fullmatch(v.strip()))]
    if not records:
        return None, None, False
    ends = [datetime.strptime(m["end"], "%y%m%dT%H%MZ") for m in records if m["end"] != VTEC_ZERO]
    key = ".".join(records[0].group("office", "phen", "sig", "etn"))
    return (max(ends) if ends else None), key, all(m["action"] in ("CAN", "EXP") for m in records)


def load_alerts_file(data: dict) -> tuple[datetime, list[dict]]:
    """'Now' and the features, from a FeatureCollection or a recorded capture."""
    now_raw = data.get("updated") or data.get("captured_at")
    if not now_raw:
        raise SystemExit("alerts file has neither 'updated' nor 'captured_at'")
    if "pages" in data:
        features = [f for p in sorted(data["pages"], key=lambda p: p["page"]) for f in p["body"].get("features") or []]
    else:
        features = data.get("features") or []
    return to_utc(now_raw), features


# ---------------------------------------------------------------- DuckDB

def load_tables(con: duckdb.DuckDBPyConnection, roster: Path, lookup: Path, features: list[dict], now: datetime) -> None:
    q = lambda p: str(p).replace("'", "''")
    con.execute(f"""
        CREATE TEMP TABLE zones AS
        SELECT row_number() OVER () AS ord, r.zone_id, r.zone_name, r.county_name AS county,
               r.county_fips, r.nws_ugc_county_code AS roster_county_ugc,
               l.county_ugc, l.same_code, l.forecast_zone_ugc AS fz_ugc
        FROM read_csv('{q(roster)}', all_varchar = true) r
        LEFT JOIN read_csv('{q(lookup)}', all_varchar = true) l USING (zone_id)
    """)
    bad = con.execute("""
        SELECT zone_id FROM zones
        WHERE county_ugc IS NULL OR county_ugc <> roster_county_ugc OR same_code <> '0' || county_fips
    """).fetchall()
    if bad:
        raise SystemExit(f"zone_code_lookup.csv is missing or disagrees with the roster for: {[b[0] for b in bad]}")

    con.execute("CREATE TEMP TABLE params AS SELECT ?::TIMESTAMP AS now", [now])
    con.execute("CREATE TEMP TABLE event_class (event VARCHAR, cls VARCHAR)")
    con.executemany("INSERT INTO event_class VALUES (?, ?)",
                    [(e, "HOLD") for e in HOLD_EVENTS] + [(e, "CAUTION") for e in CAUTION_EVENTS]
                    + [(e, "IGNORE") for e in IGNORED_EVENTS])

    con.execute("""CREATE TEMP TABLE alerts (
        seq INTEGER, alert_id VARCHAR, status VARCHAR, message_type VARCHAR, event VARCHAR, area VARCHAR,
        sent TIMESTAMP, onset TIMESTAMP, effective TIMESTAMP, ends TIMESTAMP, vtec_end TIMESTAMP,
        expires TIMESTAMP, vtec_key VARCHAR, vtec_cancel BOOLEAN)""")
    con.execute("CREATE TEMP TABLE alert_codes (alert_id VARCHAR, kind VARCHAR, code VARCHAR)")
    con.execute("CREATE TEMP TABLE alert_refs (alert_id VARCHAR, ref_id VARCHAR)")

    alerts, codes, refs, seen = [], [], [], set()
    for seq, f in enumerate(features):
        p = f.get("properties") or {}
        alert_id = p.get("id") or f.get("id")
        if not alert_id or alert_id in seen:
            continue  # the same alert on two pages counts once
        seen.add(alert_id)
        vtec_end, vtec_key, vtec_cancel = vtec_info(p)
        alerts.append((seq, alert_id, p.get("status"), p.get("messageType"), p.get("event"), p.get("areaDesc"),
                       to_utc(p.get("sent")), to_utc(p.get("onset")), to_utc(p.get("effective")),
                       to_utc(p.get("ends")), vtec_end, to_utc(p.get("expires")), vtec_key, vtec_cancel))
        geocode = p.get("geocode") or {}
        codes += [(alert_id, "UGC", c) for c in geocode.get("UGC") or []]
        codes += [(alert_id, "SAME", c) for c in geocode.get("SAME") or []]
        refs += [(alert_id, r.get("identifier")) for r in p.get("references") or [] if r.get("identifier")]
    for table, rows in (("alerts", alerts), ("alert_codes", codes), ("alert_refs", refs)):
        if rows:
            con.executemany(f"INSERT INTO {table} VALUES ({', '.join('?' * len(rows[0]))})", rows)


EVALUATE_SQL = """
-- Rule 1 matching order: SAME, then county UGC, then lookup forecast-zone UGC. Never areaDesc.
CREATE TEMP TABLE matches AS
SELECT c.alert_id, z.zone_id,
       min(CASE WHEN c.kind = 'SAME' THEN 1 WHEN c.code = z.county_ugc THEN 2 ELSE 3 END) AS rank
FROM alert_codes c JOIN zones z
  ON (c.kind = 'SAME' AND c.code = z.same_code)
  OR (c.kind = 'UGC' AND c.code IN (z.county_ugc, z.fz_ugc))
GROUP BY ALL;

CREATE TEMP TABLE evaluated AS
WITH
-- Rule 1: Updates/Cancels replace or remove the messages they reference.
replaced AS (
    SELECT DISTINCT r.ref_id FROM alert_refs r JOIN alerts a USING (alert_id) WHERE a.status = 'Actual'
),
-- Rules 2 and 4: start = onset else effective; end = ends, else VTEC end, else expires (re-check).
timed AS (
    SELECT a.*, coalesce(ec.cls, 'REVIEW') AS cls,
           coalesce(a.onset, a.effective) AS start_ts,
           coalesce(a.ends, a.vtec_end, a.expires) AS end_ts,
           CASE WHEN a.ends IS NOT NULL THEN 'ends' WHEN a.vtec_end IS NOT NULL THEN 'vtec'
                WHEN a.expires IS NOT NULL THEN 're-check' ELSE 'review' END AS end_type,
           a.message_type = 'Cancel' OR a.vtec_cancel AS is_cancel,
           a.alert_id IN (SELECT alert_id FROM matches) AS in_area
    FROM alerts a LEFT JOIN event_class ec USING (event)
)
SELECT t.*, CASE
    WHEN t.status IS DISTINCT FROM 'Actual' THEN 'not Actual'
    WHEN t.alert_id IN (SELECT ref_id FROM replaced) THEN 'replaced or cancelled by a later message'
    WHEN NOT t.in_area THEN 'outside our area'
    WHEN t.cls = 'IGNORE' THEN 'Outlook'
    WHEN t.is_cancel THEN 'Cancel message'
    WHEN t.start_ts > (SELECT now FROM params) THEN 'not started yet'
    -- a re-check time passing does not end the alert: it stays until a fresh pull drops it
    WHEN t.end_type IN ('ends', 'vtec') AND t.end_ts <= (SELECT now FROM params) THEN 'expired'
END AS reason
FROM timed t;

CREATE TEMP TABLE zone_alerts AS
WITH candidates AS (
    -- newest message per VTEC event per zone wins (a newer Cancel/expired message removes the event)
    SELECT m.zone_id, e.*,
           row_number() OVER (PARTITION BY m.zone_id, coalesce(e.vtec_key, e.alert_id)
                              ORDER BY e.sent DESC NULLS LAST, e.seq) AS newest
    FROM matches m JOIN evaluated e USING (alert_id)
    WHERE e.reason IS NULL OR e.reason IN ('Cancel message', 'not started yet', 'expired')
)
SELECT zone_id, alert_id, event, cls,
       CASE WHEN cls = 'REVIEW' THEN NULL ELSE end_ts END AS hold_end,
       CASE WHEN cls = 'REVIEW' THEN 'review' ELSE end_type END AS hold_type
FROM candidates WHERE newest = 1 AND reason IS NULL;
"""

DECISIONS_SQL = """
WITH x AS (
    SELECT za.*, cls IN ('HOLD', 'REVIEW') AS holding,
           event || ' | ' || alert_id || ' | '
             || CASE WHEN hold_end IS NULL THEN 'review'
                     ELSE 'until ' || strftime(hold_end, '%Y-%m-%dT%H:%M:%SZ') || ' (' || hold_type || ')' END AS entry
    FROM zone_alerts za
)
SELECT z.zone_id, z.zone_name, z.county,
       CASE WHEN count(*) FILTER (WHERE x.holding) > 0 THEN 'HOLD' ELSE 'GO' END AS decision,
       CASE WHEN bool_or(x.hold_type = 'review') FILTER (WHERE x.holding) THEN NULL
            ELSE strftime(max(x.hold_end) FILTER (WHERE x.holding), '%Y-%m-%dT%H:%M:%SZ') END AS hold_until_utc,
       CASE WHEN bool_or(x.hold_type = 'review') FILTER (WHERE x.holding) THEN 'review'
            -- latest end wins; on a tie, re-check is the more cautious label
            ELSE arg_max(x.hold_type, [epoch(x.hold_end), CASE WHEN x.hold_type = 're-check' THEN 1 ELSE 0 END])
                 FILTER (WHERE x.holding) END AS hold_until_type,
       string_agg(x.entry, '; ' ORDER BY x.hold_end NULLS LAST, x.event, x.alert_id) FILTER (WHERE x.holding) AS holding_alerts,
       string_agg(x.entry, '; ' ORDER BY x.hold_end NULLS LAST, x.event, x.alert_id) FILTER (WHERE NOT x.holding) AS caution_flags,
       strftime((SELECT now FROM params), '%Y-%m-%dT%H:%M:%SZ') AS as_of_utc
FROM zones z LEFT JOIN x USING (zone_id)
GROUP BY z.ord, z.zone_id, z.zone_name, z.county
ORDER BY z.ord
"""

IGNORED_SQL = """
SELECT event, alert_id, area, coalesce(reason, 'replaced by a newer message for the same VTEC event')
FROM evaluated e
WHERE reason IS NOT NULL OR alert_id NOT IN (SELECT alert_id FROM zone_alerts)
ORDER BY seq
"""

# Rule 1: UGC codes matching none of our zones, only for alerts that matched at least one zone.
UNMATCHED_SQL = """
SELECT DISTINCT c.code, e.event, e.alert_id
FROM alert_codes c JOIN evaluated e USING (alert_id)
WHERE c.kind = 'UGC' AND e.in_area
  AND c.code NOT IN (SELECT county_ugc FROM zones UNION SELECT fz_ugc FROM zones)
ORDER BY c.code, e.alert_id
"""


def run(roster: Path, lookup: Path, data: dict) -> Result:
    now, features = load_alerts_file(data)
    con = duckdb.connect()
    try:
        load_tables(con, roster, lookup, features, now)
        con.execute(EVALUATE_SQL)
        cur = con.execute(DECISIONS_SQL)
        cols = [d[0] for d in cur.description]
        decisions = [{k: ("" if v is None else v) for k, v in zip(cols, row)} for row in cur.fetchall()]
        ignored = con.execute(IGNORED_SQL).fetchall()
        unmatched = con.execute(UNMATCHED_SQL).fetchall()
    finally:
        con.close()
    return Result(now, decisions, ignored, unmatched)


# ---------------------------------------------------------------- output

def write_csv(rows: list[dict], path: Path) -> None:
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=OUTPUT_COLUMNS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def print_summary(res: Result, out: Path) -> None:
    holds = [d for d in res.decisions if d["decision"] == "HOLD"]
    gos = [d for d in res.decisions if d["decision"] == "GO"]
    print(f"Zone decisions as of {res.now:%Y-%m-%dT%H:%M:%SZ} -> {out.name} ({len(res.decisions)} rows)")
    print(f"HOLD: {len(holds)}   GO: {len(gos)}\n")
    print("HOLD zones:")
    for d in holds:
        until = d["hold_until_utc"] or "-"
        print(f"  {d['zone_id']:8} {d['zone_name']:20} until {until:20} ({d['hold_until_type']})")
    print("\nGO zones (caution flags):")
    for d in gos:
        flags = "; ".join(e.split(" | ")[0] for e in d["caution_flags"].split("; ")) if d["caution_flags"] else "none"
        print(f"  {d['zone_id']:8} {d['zone_name']:20} {flags}")
    print("\nIgnored alerts:")
    for event, alert_id, area, reason in res.ignored or [("-", "", "", "none")]:
        print(f"  {event} [{area}] {alert_id}: {reason}")
    print("\nUnmatched UGC codes (in alerts that also matched our zones):")
    for code, event, alert_id in res.unmatched or [("none", "", "")]:
        print(f"  {code}  {event} {alert_id}".rstrip())


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--alerts", type=Path, default=DEFAULT_ALERTS, help="alerts JSON (snapshot or capture)")
    ap.add_argument("--out", type=Path, default=OUTPUT_PATH, help="output CSV (default: zone_decisions.csv)")
    args = ap.parse_args(argv)

    with open(args.alerts, encoding="utf-8") as fh:
        data = json.load(fh)
    res = run(ROSTER_PATH, LOOKUP_PATH, data)
    if len(res.decisions) != EXPECTED_ZONES:
        print(f"ERROR: expected {EXPECTED_ZONES} zones, got {len(res.decisions)}; nothing written", file=sys.stderr)
        return 1
    write_csv(res.decisions, args.out)
    print_summary(res, args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
