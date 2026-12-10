# Puller prompt (for Joe)

- **Reads:** `NWS_API_NOTES.md`, `data/zone_roster.csv`, `zone_code_lookup.csv`, `data/nws_alerts_capture.json`
- **Writes:** `zone_alerts.csv`
- **Relies on:** [`NWS_API_NOTES.md`](NWS_API_NOTES.md)
  - §4 matching rule: county UGC, SAME, or the lookup forecast-zone code, never areaDesc
  - §6 time rules: UTC; `ends`, then VTEC end, else `expires` as re-check-by
  - §7 retry rule
- **How to re-run:** open Claude Code in this repo and paste the prompt below, followed by the extra rules after it. Then check the result with:

  ```powershell
  .venv\Scripts\python.exe puller.py --capture data/nws_alerts_capture.json
  ```

## Prompt

```text
Write puller.py using NWS_API_NOTES.md and zone_code_lookup.csv. If zone_code_lookup.csv doesn't exist yet, create it first: one row per roster zone with zone_id, county_name, county_ugc, same_code (FIPS with leading 0), forecast_zone_ugc as used in the capture (pair geocode.SAME with geocode.UGC in order; Madison IL ILZ059, St. Clair IL ILZ064, Monroe IL ILZ065; Missouri matches the roster; Lincoln and Warren keep roster values marked "roster, unverified"), roster_forecast_zone, source. The puller should: load the 30 zones from data/zone_roster.csv plus the lookup; fetch /alerts/active with the zone filter for only our codes, User-Agent and Accept headers, follow pagination.next, and use the retry rule from the notes; with --capture data/nws_alerts_capture.json read the recorded capture instead, using its captured_at as "now". Match alerts to zones only by county UGC, SAME or the lookup forecast-zone code, never areaDesc; ignore alerts outside our zones; handle Update/Cancel so superseded alerts don't count twice. Convert all times to UTC; hazard end = ends, else VTEC end (ignore all-zero), else expires marked re-check-by; drop alerts already over, flag ones not started yet. Write zone_alerts.csv in the repo root with every one of the 30 zones (one row per zone and alert; zones with no alert get a "no active alert" row), including zone_id, zone_name, alert_id, event, severity, message_type, matched_on, onset_utc, hazard_end_utc, end_source, not_started_yet, data_source, fetched_at_utc and is_stale. Don't decide HOLD/GO. On a live failure after retries, keep the last good pull and mark rows stale, never invent GO. Run it with --capture and check: 30 zones present, Waterloo has the Tornado Watch and the special statement, Washington and Union have the page-2 warning, Troy and Warrenton have no alert, Kansas City/Springfield are excluded. Show me the summary and row count per zone, make sure zone_alerts.csv and zone_code_lookup.csv are NOT ignored by .gitignore, then commit puller.py, zone_code_lookup.csv, zone_alerts.csv and any notes/README changes, and push to main.
```

## Extra rules decided while building (include these when re-running)

The prompt above doesn't specify these. Paste them after it so a re-run rebuilds the same puller.

```text
Extra rules:
1. User-Agent contact: read it from --contact or the NWS_CONTACT environment variable. If neither is set, send "(stl-weather-alert-puller)" without a contact and log a warning. Never reuse the email address from the capture.
2. Only alerts with status "Actual" count; ignore test, exercise, system and draft messages.
3. An alert whose hazard end comes only from expires (end_source expires_recheck_by) stays listed even after that time has passed, until a newer pull drops it. Only drop alerts as "already over" when the end came from ends or the VTEC end.
4. If a live pull fails and there is no previous good pull, write one row per zone (30 rows) with event "NO DATA: live pull failed, no previous good pull" and is_stale true. Never write "no active alert" when we don't know.
5. On a live failure, exit with code 2. Save the last good live pull to .cache/last_good_live_pull.json (gitignored), and use it for the stale rows. A broken capture file fails the run with exit code 1 and doesn't touch that cache.
```

## Stage 2: zone decisions

- **Reads:** `data/zone_roster.csv`, `zone_code_lookup.csv`, and an alerts file given with `--alerts` (default `data/nws_alerts_snapshot_2026-11-30.json`)
- **Writes:** `zone_decisions.csv`
- **Relies on:** the "HOLD / GO rules" in `README.md`, and the time rules in §6 of `NWS_API_NOTES.md`
- **How to re-run:** paste the prompt below into Claude Code in this repo. Then check the result with:

  ```powershell
  .venv\Scripts\python.exe decide.py
  .venv\Scripts\python.exe -m unittest discover -s tests -v
  ```

  The expected result is 19 HOLD and 11 GO. Re-running the prompt also commits and pushes to main.

```text
No, don't change puller.py. Put the unmatched-UGC list in the new decision step instead, and only for alerts that also matched at least one of our zones.

Now build the Stage 2 decision step. Follow the "HOLD / GO rules" in README.md exactly, and use NWS_API_NOTES.md for the time rules.

1. Create decide.py using DuckDB (add duckdb to requirements.txt and install it into .venv). Inputs: data/zone_roster.csv, zone_code_lookup.csv, and an alerts file given with --alerts (default data/nws_alerts_snapshot_2026-11-30.json). "Now" = the file's updated time, or captured_at if there is no updated.
2. Write zone_decisions.csv with exactly 30 rows, one per zone, with these columns: zone_id, zone_name, county, decision (HOLD / GO), hold_until_utc, hold_until_type (ends / vtec / re-check / review), holding_alerts (event + id + end, separated by "; "), caution_flags, as_of_utc. All times in UTC with a Z.
3. Print a summary: HOLD and GO counts, each HOLD zone with its end time, ignored alerts with the reason (outside our area, Outlook, expired, not Actual), and the unmatched UGC codes described above.
4. Add tests for: overlapping warnings (latest end wins), ends null -> expires re-check, both null -> review, an unknown event type -> HOLD for review, an Update replacing an older alert, a Cancel removing one, and an out-of-area county being ignored.
5. Run it on the snapshot and check it against my expected result: 19 HOLD (St. Louis County zones until 21:30Z, St. Charles until 21:45Z, Jefferson re-check at 22:00Z, Madison until 22:15Z) and 11 GO with caution flags (watch, wind advisory, special weather statement, flood advisory). The Pike/Jersey warning must be ignored. If anything differs, stop and tell me which zone and why before changing anything.
6. Add this prompt to PROMPT.md under a "Stage 2: zone decisions" heading, add a short "Zone decisions" section to README.md (how to run it), then commit and push to main. Don't change zone_roster.csv.
```

## Appendix: prompt that created zone_code_lookup.csv

> **Warning:** re-running this prompt rewrites section 4 of `NWS_API_NOTES.md` (and commits and pushes to main).

```text
Joe wants a small lookup that maps each roster zone to the codes the capture actually uses. Create zone_code_lookup.csv in the repo root (not in data/, so it gets committed) with one row per roster zone (30 rows): zone_id, county_name, county_ugc, same_code (FIPS with leading 0), forecast_zone_ugc (as used in the capture), roster_forecast_zone, source. Derive forecast_zone_ugc from the capture's zone-based alerts by pairing geocode.SAME with geocode.UGC in order (check against areaDesc order). Expected result: Madison IL ILZ059, St. Clair IL ILZ064, Monroe IL ILZ065; the Missouri ones match the roster; Lincoln (MOZ041) and Warren (MOZ062) aren't in the capture, so keep the roster value and mark source as "roster, unverified". Also update section 4 of NWS_API_NOTES.md: Joe decided forecast-zone codes can't be only a cross-check because watches and advisories carry only those, so the puller matches on county UGC, SAME and the lookup's forecast-zone code. Show me the table, then commit and push to main.
```
