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

## Appendix: prompt that created zone_code_lookup.csv

> **Warning:** re-running this prompt rewrites section 4 of `NWS_API_NOTES.md` (and commits and pushes to main).

```text
Joe wants a small lookup that maps each roster zone to the codes the capture actually uses. Create zone_code_lookup.csv in the repo root (not in data/, so it gets committed) with one row per roster zone (30 rows): zone_id, county_name, county_ugc, same_code (FIPS with leading 0), forecast_zone_ugc (as used in the capture), roster_forecast_zone, source. Derive forecast_zone_ugc from the capture's zone-based alerts by pairing geocode.SAME with geocode.UGC in order (check against areaDesc order). Expected result: Madison IL ILZ059, St. Clair IL ILZ064, Monroe IL ILZ065; the Missouri ones match the roster; Lincoln (MOZ041) and Warren (MOZ062) aren't in the capture, so keep the roster value and mark source as "roster, unverified". Also update section 4 of NWS_API_NOTES.md: Joe decided forecast-zone codes can't be only a cross-check because watches and advisories carry only those, so the puller matches on county UGC, SAME and the lookup's forecast-zone code. Show me the table, then commit and push to main.
```
