"""STL weather alert puller.

Pulls active NWS alerts for our 30 delivery zones and writes zone_alerts.csv.
Rules come from NWS_API_NOTES.md; zone codes from data/zone_roster.csv and
zone_code_lookup.csv. This script reports alerts only. It never decides HOLD/GO.

Usage:
    python puller.py                                         # live pull
    python puller.py --capture data/nws_alerts_capture.json  # recorded capture

Set the User-Agent contact with --contact or the NWS_CONTACT environment
variable (use a team mailbox).
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import random
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
ROSTER_PATH = ROOT / "data" / "zone_roster.csv"
LOOKUP_PATH = ROOT / "zone_code_lookup.csv"
OUTPUT_PATH = ROOT / "zone_alerts.csv"
LAST_GOOD_PATH = ROOT / ".cache" / "last_good_live_pull.json"
LOG_PATH = ROOT / "puller.log"

API_URL = "https://api.weather.gov/alerts/active"
APP_NAME = "stl-weather-alert-puller"

# Retry rule (NWS_API_NOTES.md section 7).
RETRY_STATUSES = {429, 500, 502, 503, 504}
MAX_ATTEMPTS = 4
BACKOFF_SECONDS = (2, 4, 8)
RETRY_AFTER_CAP = 60
TIMEOUT = (10, 30)  # connect, read
MAX_PAGES = 50  # guards against a pagination loop

# UGC format from the OpenAPI spec (NWSZoneID).
UGC_RE = re.compile(
    r"^(A[KLMNRSZ]|C[AOT]|D[CE]|F[LM]|G[AMU]|I[ADLN]|K[SY]|L[ACEHMOS]|M[ADEHINOPST]"
    r"|N[CDEHJMVY]|O[HKR]|P[AHKMRSWZ]|S[CDL]|T[NX]|UT|V[AIT]|W[AIVY]|[HR]I)[CZ]\d{3}$"
)
# P-VTEC: /k.aaa.cccc.pp.s.####.yymmddThhnnZ-yymmddThhnnZ/
VTEC_RE = re.compile(
    r"/[OTEX]\.(?P<action>[A-Z]{3})\.(?P<office>[A-Z]{4})\.(?P<phen>[A-Z]{2})\.(?P<sig>[A-Z])"
    r"\.(?P<etn>\d{4})\.(?P<begin>\d{6}T\d{4}Z)-(?P<end>\d{6}T\d{4}Z)/"
)
VTEC_ZERO = "000000T0000Z"
ENDED_VTEC_ACTIONS = {"CAN", "EXP"}

SEVERITY_RANK = {"Extreme": 0, "Severe": 1, "Moderate": 2, "Minor": 3, "Unknown": 4}

OUTPUT_COLUMNS = [
    "zone_id", "zone_name", "alert_id", "event", "severity", "message_type",
    "matched_on", "onset_utc", "hazard_end_utc", "end_source", "not_started_yet",
    "data_source", "fetched_at_utc", "is_stale",
]

log = logging.getLogger("puller")


class PullFailed(Exception):
    """A pull could not be completed. Nothing from it may be used."""


@dataclass(frozen=True)
class Zone:
    zone_id: str
    zone_name: str
    county_ugc: str
    same_code: str
    forecast_zone_ugc: str


# ---------------------------------------------------------------- zones

def load_zones(roster_path: Path = ROSTER_PATH, lookup_path: Path = LOOKUP_PATH) -> list[Zone]:
    with open(roster_path, newline="", encoding="utf-8") as fh:
        roster = list(csv.DictReader(fh))
    with open(lookup_path, newline="", encoding="utf-8") as fh:
        lookup = {row["zone_id"]: row for row in csv.DictReader(fh)}

    zones = []
    for r in roster:
        lk = lookup.get(r["zone_id"])
        if lk is None:
            raise SystemExit(f"{r['zone_id']} is in the roster but not in {lookup_path.name}")
        same = "0" + r["county_fips"]
        if lk["county_ugc"] != r["nws_ugc_county_code"] or lk["same_code"] != same:
            raise SystemExit(f"{r['zone_id']}: lookup county/SAME codes disagree with the roster")
        for code in (lk["county_ugc"], lk["forecast_zone_ugc"]):
            if not UGC_RE.match(code):
                raise SystemExit(f"{r['zone_id']}: invalid UGC {code!r}")
        zones.append(Zone(r["zone_id"], r["zone_name"], lk["county_ugc"], same, lk["forecast_zone_ugc"]))

    extra = set(lookup) - {z.zone_id for z in zones}
    if extra:
        raise SystemExit(f"{lookup_path.name} has zones not in the roster: {sorted(extra)}")
    return zones


def query_codes(zones: list[Zone]) -> list[str]:
    """County UGC plus lookup forecast-zone UGC for every zone, deduplicated."""
    return sorted({z.county_ugc for z in zones} | {z.forecast_zone_ugc for z in zones})


# ---------------------------------------------------------------- live fetch

def user_agent(contact: str | None) -> str:
    if not contact:
        log.warning("No contact set (--contact or NWS_CONTACT); NWS recommends one in the User-Agent")
        return f"({APP_NAME})"
    return f"({APP_NAME}, {contact})"


def retry_after_seconds(value: str | None) -> float | None:
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            seconds = (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError):
            return None
    return min(max(seconds, 0.0), RETRY_AFTER_CAP)


def get_page(session: requests.Session, url: str, params: dict | None) -> dict:
    """One page, with the retry rule. Raises PullFailed when it gives up."""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        retry_after = None
        try:
            resp = session.get(url, params=params, timeout=TIMEOUT)
        except (requests.Timeout, requests.ConnectionError, requests.exceptions.ChunkedEncodingError,
                requests.exceptions.ContentDecodingError) as exc:
            # ChunkedEncodingError / ContentDecodingError: the body was cut off mid-transfer.
            problem = f"{type(exc).__name__}: {exc}"
        else:
            if resp.status_code == 200:
                try:
                    body = resp.json()
                except ValueError as exc:
                    raise PullFailed(f"{resp.url}: invalid or cut-off JSON ({exc})") from exc
                if not isinstance(body, dict) or not isinstance(body.get("features"), list):
                    raise PullFailed(f"{resp.url}: response is not a FeatureCollection with a features list")
                return body
            if resp.status_code not in RETRY_STATUSES:
                # 400/403/404 and anything else not on the retry list: fail fast.
                raise PullFailed(f"{resp.url}: HTTP {resp.status_code} (not retried): {resp.text[:300]}")
            problem = f"HTTP {resp.status_code}"
            retry_after = retry_after_seconds(resp.headers.get("Retry-After"))

        if attempt == MAX_ATTEMPTS:
            raise PullFailed(f"{url}: {problem}; gave up after {MAX_ATTEMPTS} attempts")
        if retry_after is not None:
            wait = retry_after
        else:
            base = BACKOFF_SECONDS[attempt - 1]
            wait = base + random.uniform(0, base / 2)
        log.warning("%s: %s (attempt %d/%d); retrying in %.1fs", url, problem, attempt, MAX_ATTEMPTS, wait)
        time.sleep(wait)
    raise AssertionError("unreachable")


def fetch_live(codes: list[str], contact: str | None, session: requests.Session | None = None, *,
               user_agent_header: str | None = None, api_url: str = API_URL) -> tuple[list[dict], datetime]:
    """Every page of /alerts/active for our codes. Any page failing fails the pull.

    user_agent_header, if given, is sent as-is (job.py's NWS_USER_AGENT); otherwise
    the header is built from contact (puller.py's --contact / NWS_CONTACT).
    """
    session = session or requests.Session()
    session.headers.update({"User-Agent": user_agent_header or user_agent(contact), "Accept": "application/geo+json"})
    fetched_at = datetime.now(timezone.utc)
    url: str | None = api_url
    params: dict | None = {"zone": ",".join(codes)}
    features: list[dict] = []
    for _ in range(MAX_PAGES):
        body = get_page(session, url, params)
        features.extend(body["features"])
        url = (body.get("pagination") or {}).get("next")
        params = None  # next already carries the full query
        if not url:
            return features, fetched_at
    raise PullFailed(f"more than {MAX_PAGES} pages; stopping")


# ---------------------------------------------------------------- capture

def load_capture(path: Path) -> tuple[list[dict], datetime]:
    """Features from a recorded capture, with captured_at as 'now'."""
    with open(path, encoding="utf-8") as fh:
        cap = json.load(fh)
    pages = sorted(cap["pages"], key=lambda p: p["page"])
    features: list[dict] = []
    for i, page in enumerate(pages):
        if page.get("http_status") != 200:
            raise PullFailed(f"capture page {page['page']} has HTTP {page.get('http_status')}")
        body = page["body"]
        features.extend(body.get("features") or [])
        nxt = (body.get("pagination") or {}).get("next")
        expected = pages[i + 1]["request_url"] if i + 1 < len(pages) else None
        if nxt != expected:
            raise PullFailed(f"capture page {page['page']}: pagination.next {nxt!r} does not lead to {expected!r}")
    return features, parse_time(cap["captured_at"])


# ---------------------------------------------------------------- alert logic

def parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError(f"time without offset: {value!r}")
    return dt.astimezone(timezone.utc)


def vtec_records(props: dict) -> list[re.Match]:
    return [m for v in (props.get("parameters") or {}).get("VTEC") or [] if (m := VTEC_RE.fullmatch(v.strip()))]


def vtec_time(stamp: str) -> datetime | None:
    if stamp == VTEC_ZERO:
        return None
    return datetime.strptime(stamp, "%y%m%dT%H%MZ").replace(tzinfo=timezone.utc)


def hazard_end(props: dict) -> tuple[datetime | None, str]:
    """ends, else VTEC end (all-zero ignored), else expires as re-check-by."""
    ends = parse_time(props.get("ends"))
    if ends:
        return ends, "ends"
    vtec_ends = [t for m in vtec_records(props) if (t := vtec_time(m["end"]))]
    if vtec_ends:
        return max(vtec_ends), "vtec_end"
    return parse_time(props.get("expires")), "expires_recheck_by"


def current_alerts(features: list[dict]) -> list[dict]:
    """Drop duplicates, non-actual messages, cancellations and superseded messages."""
    by_id: dict[str, dict] = {}
    for f in features:
        by_id.setdefault(f["properties"]["id"], f)  # same alert on two pages counts once
    superseded = {ref.get("identifier") for f in by_id.values() for ref in f["properties"].get("references") or []}

    kept = []
    for alert_id, f in by_id.items():
        p = f["properties"]
        if p.get("status") != "Actual":
            log.info("skip %s: status %s", alert_id, p.get("status"))
        elif alert_id in superseded:
            log.info("skip %s: superseded by a later Update/Cancel", alert_id)
        elif p.get("messageType") == "Cancel":
            log.info("skip %s: Cancel message", alert_id)
        elif (vt := vtec_records(p)) and all(m["action"] in ENDED_VTEC_ACTIONS for m in vt):
            log.info("skip %s: VTEC says cancelled/expired", alert_id)
        else:
            kept.append(f)
    return kept


def match_zone(zone: Zone, props: dict) -> list[str]:
    """Which of our codes the alert carries. Never looks at areaDesc."""
    geocode = props.get("geocode") or {}
    ugc, same = set(geocode.get("UGC") or []), set(geocode.get("SAME") or [])
    hits = []
    if zone.county_ugc in ugc:
        hits.append(f"county_ugc:{zone.county_ugc}")
    if zone.same_code in same:
        hits.append(f"same:{zone.same_code}")
    if zone.forecast_zone_ugc in ugc:
        hits.append(f"forecast_zone_ugc:{zone.forecast_zone_ugc}")
    return hits


def vtec_key(props: dict) -> tuple | None:
    vt = vtec_records(props)
    return (vt[0]["office"], vt[0]["phen"], vt[0]["sig"], vt[0]["etn"]) if vt else None


def fmt(dt: datetime | None) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ") if dt else ""


def build_rows(zones: list[Zone], features: list[dict], now: datetime, data_source: str) -> list[dict]:
    alerts = current_alerts(features)
    rows: list[dict] = []
    for zone in zones:
        matched = []
        for f in alerts:
            p = f["properties"]
            hits = match_zone(zone, p)
            if not hits:
                continue
            end, end_source = hazard_end(p)
            if end and end <= now and end_source != "expires_recheck_by":
                continue  # hazard already over
            onset = parse_time(p.get("onset")) or parse_time(p.get("effective"))
            matched.append((p, hits, onset, end, end_source))

        # Same VTEC event in two messages for this zone: keep only the newest.
        newest: dict[tuple, tuple] = {}
        for item in matched:
            key = vtec_key(item[0]) or ("id", item[0]["id"])
            if key not in newest or parse_time(item[0]["sent"]) > parse_time(newest[key][0]["sent"]):
                newest[key] = item
        matched = sorted(newest.values(), key=lambda i: (SEVERITY_RANK.get(i[0].get("severity"), 9), i[2] or now))

        base = {"zone_id": zone.zone_id, "zone_name": zone.zone_name, "data_source": data_source,
                "fetched_at_utc": fmt(now), "is_stale": "false"}
        if not matched:
            rows.append({**base, "event": "no active alert"})
        for p, hits, onset, end, end_source in matched:
            rows.append({
                **base,
                "alert_id": p["id"],
                "event": p.get("event", ""),
                "severity": p.get("severity", ""),
                "message_type": p.get("messageType", ""),
                "matched_on": ";".join(hits),
                "onset_utc": fmt(onset),
                "hazard_end_utc": fmt(end),
                "end_source": end_source,
                "not_started_yet": str(bool(onset and onset > now)).lower(),
            })
    return [{col: row.get(col, "") for col in OUTPUT_COLUMNS} for row in rows]


# ---------------------------------------------------------------- output

def write_rows(rows: list[dict], path: Path) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=OUTPUT_COLUMNS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    os.replace(tmp, path)  # never leave a half-written file


def save_last_good(rows: list[dict]) -> None:
    LAST_GOOD_PATH.parent.mkdir(parents=True, exist_ok=True)
    LAST_GOOD_PATH.write_text(json.dumps(rows, indent=1), encoding="utf-8")


def stale_rows(zones: list[Zone]) -> list[dict]:
    """Last good live pull with every row marked stale; never a fresh 'all clear'."""
    if LAST_GOOD_PATH.exists():
        rows = json.loads(LAST_GOOD_PATH.read_text(encoding="utf-8"))
        for row in rows:
            row["is_stale"] = "true"  # fetched_at_utc keeps the last good fetch time
        return rows
    return [{col: "" for col in OUTPUT_COLUMNS} | {
        "zone_id": z.zone_id, "zone_name": z.zone_name, "event": "NO DATA: live pull failed, no previous good pull",
        "data_source": "live", "is_stale": "true"} for z in zones]


def print_summary(rows: list[dict], zones: list[Zone], now_label: str, out: Path) -> None:
    print(f"\n{out.name}: {len(rows)} rows, {len({r['zone_id'] for r in rows})} of {len(zones)} zones, as of {now_label}")
    print(f"{'zone':8} {'name':20} {'rows':>4}  alerts")
    for z in zones:
        zr = [r for r in rows if r["zone_id"] == z.zone_id]
        alerts = [r["event"] + (" (not started)" if r["not_started_yet"] == "true" else "") for r in zr if r["alert_id"]]
        stale = " [STALE]" if any(r["is_stale"] == "true" for r in zr) else ""
        print(f"{z.zone_id:8} {z.zone_name:20} {len(zr):>4}  {'; '.join(alerts) or zr[0]['event']}{stale}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--capture", type=Path, help="read a recorded capture instead of calling the API")
    ap.add_argument("--contact", default=os.environ.get("NWS_CONTACT"), help="contact email/website for the User-Agent")
    ap.add_argument("--out", type=Path, default=OUTPUT_PATH, help="output CSV (default: zone_alerts.csv)")
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.StreamHandler(), logging.FileHandler(LOG_PATH, encoding="utf-8")])
    zones = load_zones()
    codes = query_codes(zones)
    log.info("%d zones loaded; querying %d codes: %s", len(zones), len(codes), ",".join(codes))

    try:
        if args.capture:
            features, now = load_capture(args.capture)
            source = f"capture:{args.capture.as_posix()}"
        else:
            features, now = fetch_live(codes, args.contact)
            source = "live"
        rows = build_rows(zones, features, now, source)
    except PullFailed as exc:
        log.error("PULL FAILED: %s", exc)
        if args.capture:
            return 1  # a bad capture file says nothing about live conditions
        rows = stale_rows(zones)
        write_rows(rows, args.out)
        log.error("Wrote last good pull to %s with every zone marked STALE", args.out.name)
        print_summary(rows, zones, "last good pull (STALE)", args.out)
        return 2

    if not args.capture:
        save_last_good(rows)
    write_rows(rows, args.out)
    log.info("%d features in pull; wrote %d rows to %s", len(features), len(rows), args.out.name)
    print_summary(rows, zones, fmt(now), args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
