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

## Stage 3: Docker image

- **Reads:** `puller.py`, `decide.py`, `zone_code_lookup.csv`, the roster mounted at `/data/amazon_stl_delivery_zones.csv` (read-only)
- **Writes:** `Dockerfile`, `.dockerignore`, `job.py`, `tests/test_job.py`, `.env` (local only, never committed); at run time the table `zone_decisions` in `/data/zone_decisions.duckdb`
- **Relies on:** the "HOLD / GO rules" and "Board freshness" sections in `README.md`, and the retry rule in §7 of `NWS_API_NOTES.md`
- **How to re-run:** paste the prompt below into Claude Code in this repo. Claude can't write your address into `.env`; create it yourself (see the README's "Docker job" section). Then check the result with:

  ```bash
  python -m unittest discover -s tests -v
  docker build -t last-mile/nws-tornado-hold-go .
  docker run --rm --env-file .env -v "$PWD/data:/data" \
    -v "$PWD/data/amazon_stl_delivery_zones.csv:/data/amazon_stl_delivery_zones.csv:ro" \
    last-mile/nws-tornado-hold-go
  ```

  The expected result is 30 rows in `zone_decisions` after every run. Re-running the prompt also commits and pushes to main.

```text
Stage 3, part 1: pack the job into a Docker image. We're in a GitHub Codespace (Linux, Docker available). data/ is gitignored and must stay out of git.

1. Create a Dockerfile on a slim Python 3.12 base that works on arm64 and amd64, plus a .dockerignore that excludes .env, .venv, data/, .cache/, .git and logs. Image name: last-mile/nws-tornado-hold-go. No settings or keys inside the image. Add .env to .gitignore too.
2. One entry point (e.g. job.py) that does a live pull with puller.py's logic, then decide.py's logic, and writes the table zone_decisions (30 rows, one per zone_id) into /data/zone_decisions.duckdb, adding a refreshed_at column (UTC).
3. Settings from environment variables only. NWS_USER_AGENT is required: exit with an error if it's missing, and use it as the User-Agent header (keep NWS_CONTACT working for the old scripts). Roster path default /data/amazon_stl_delivery_zones.csv, mounted read-only; never write to it. Ask me for my contact email, and put NWS_USER_AGENT="(last-mile-data-eng, <my email>)" in a .env file that is never committed.
4. Safe writes: build the new 30 rows first, then replace the table inside one transaction. Running twice gives exactly 30 rows, no duplicates. On an incomplete pull (timeout, HTTP error, cut-off response, missing pages) exit non-zero and leave the previous table and its refreshed_at untouched.
5. Logs to stdout, all times stored in UTC. Never print the contact part of NWS_USER_AGENT.
6. Add to README a "Board freshness" rule in my words: dispatchers see an out-of-date warning as soon as refreshed_at is more than 60 minutes old (one missed hourly pull); after two missed pulls (over 120 minutes) no zone is treated as GO from that data.
7. Build the image, run it twice with data/ mounted at /data (roster read-only) and check zone_decisions has 30 rows both times. Then run it with an unreachable API URL and check the exit code is non-zero and the table and refreshed_at are unchanged. Add tests where possible. Add this prompt to PROMPT.md under "Stage 3: Docker image". Show me the results, then commit and push to main.
```

## Stage 3: Airflow schedule

- **Reads:** the image `last-mile/nws-tornado-hold-go` (Stage 3: Docker image), `.env` (`NWS_USER_AGENT`)
- **Writes:** `dags/nws_tornado_hold_go_hourly.py`, `docker-compose.airflow.yml`, `tests/test_dag.py`, `run_logs/manual_trigger.log`, the "Hourly schedule" section in `README.md`
- **How to re-run:** paste the prompt below into Claude Code in this repo, after the Docker image prompt. Then check the result with the commands in the README's "Hourly schedule" section. The expected result is a successful manual run and 30 rows in `zone_decisions` with a fresh `refreshed_at`. Re-running the prompt overwrites `run_logs/manual_trigger.log`, and commits and pushes to main.

```text
Stage 3, part 2: schedule the job hourly in Airflow, following the platform conventions exactly.

1. Create dags/nws_tornado_hold_go_hourly.py using DockerOperator from apache-airflow-providers-docker:
   dag_id "nws_tornado_hold_go_hourly"; schedule "0 * * * *" (UTC) with a fixed UTC start_date; catchup=False; max_active_runs=1; retries=2; retry_delay 5 minutes; execution_timeout 20 minutes; owner "last-mile-data-eng"; tags ["last_mile", "severe_weather"].
   Image last-mile/nws-tornado-hold-go. Mount the roster read-only at /data/amazon_stl_delivery_zones.csv and the DuckDB file at /data/zone_decisions.duckdb (host paths from env vars, not hard-coded). Pass NWS_USER_AGENT from the Airflow environment, never written in the DAG. Logs go to stdout so they show in the task log.
2. Run Airflow locally here in the Codespace with a small docker-compose file (airflow standalone is fine), with the Docker socket mounted so DockerOperator can start the container. Read NWS_USER_AGENT from .env. Don't commit any passwords; print the admin login only in the terminal.
3. Add tests/test_dag.py that loads the DAG with DagBag, asserts no import errors, and asserts every setting in step 1.
4. Trigger the DAG once by hand, wait for success, then save the task log to run_logs/manual_trigger.log (check it does not contain my email). Confirm zone_decisions has 30 rows with a fresh refreshed_at, trigger once more and confirm still 30 rows.
5. Add a "Hourly schedule" section to README (how to start Airflow, trigger, and where the log is) and add this prompt to PROMPT.md under "Stage 3: Airflow schedule". Commit and push to main: the Dockerfile, the DAG, the tests and run_logs/manual_trigger.log must be in the repo.
```

## Stage 4: dispatch board

- **Reads:** the table `zone_decisions` (read-only) in the DuckDB file, `data/nws_alerts_snapshot_2026-12-17.json` for the sample
- **Writes:** `board.py`, `tests/test_board.py`, `board/sample_2026-12-17.html`; changes `job.py` (rebuilds the board, `BOARD_PATH`, `ALERTS_FILE` replay), the DAG (mounts the board folder), `Dockerfile`, `docker-compose.airflow.yml`; at run time `board/index.html` (gitignored)
- **Relies on:** the "HOLD / GO rules", "Board freshness" and "Dispatch board" sections in `README.md`
- **How to re-run:** paste the prompt below into Claude Code in this repo, after the Stage 3 prompts. Then check the result with:

  ```bash
  python -m unittest discover -s tests -v
  ALERTS_FILE=data/nws_alerts_snapshot_2026-12-17.json ROSTER_PATH=data/amazon_stl_delivery_zones.csv \
    LOOKUP_PATH=zone_code_lookup.csv DB_PATH=/tmp/zone_decisions_2026-12-17.duckdb \
    BOARD_PATH=board/sample_2026-12-17.html python job.py
  ```

  The expected result is 21 HOLD and 9 GO. Re-running the prompt overwrites `board/sample_2026-12-17.html`, and commits and pushes to main.

```text
Stage 4: build the zone dispatch board. Follow the HOLD / GO and Board freshness rules in README.md.

1. Create board.py that reads zone_decisions read-only from the DuckDB file (path from env var, default /data/zone_decisions.duckdb) and writes one self-contained page, board/index.html (no external CSS/JS).
2. Show all 30 zones in one screen: HOLD zones first, sorted by soonest hold end; then GO zones. For each zone: zone_id, name, county, decision, hold_until in UTC and America/Chicago, hold type (ends / re-check / review), every triggering alert, caution flags. Big, clear HOLD/GO colours that also work for colour-blind users (use text labels, not colour alone).
3. Freshness: show refreshed_at and the board's age. If age > 60 minutes, show a red banner "Board out of date: last complete pull at <time>". If age > 120 minutes, show no zone as GO: GO zones become CHECK. If a hold's end time has passed, label it "ended, confirm on next pull" instead of changing it to GO.
4. Run job.py's decision step against data/NWS Active Alerts Snapshot for 17 December (save it as data/nws_alerts_snapshot_2026-12-17.json; I'll upload it) and build the board from that. Expected: 21 HOLD (St. Louis County Z05–Z12 until 21:45Z ends; St. Charles Z13–Z17 re-check 21:45Z; Jefferson Z18–Z20 until 21:20Z; Madison Z25–Z27 until 21:30Z; St. Clair Z28–Z29 until 21:40Z) and 9 GO (Z01–Z04 and Z30 Tornado Watch flag; Z21–Z22 Flood Advisory; Z24 Special Weather Statement; Z23 no alerts). Crawford MO and the Kansas alerts are ignored. If anything differs, stop and tell me which zone and why.
5. Tests: the 21/9 result on the 17 Dec feed, the 60-minute banner, the 120-minute CHECK rule, and an ended hold not flipping to GO.
6. Make job.py rebuild the board after each successful run, so the Airflow job refreshes it hourly. Save a screenshot or copy of the 17 Dec board as board/sample_2026-12-17.html.
7. Add a "Dispatch board" section to README, add this prompt to PROMPT.md under "Stage 4: dispatch board", then commit and push to main. Don't commit data/ or .env.
```

## Extra rules decided while building Stage 4 (include these when re-running)

```text
Extra rules:
1. The page also carries a small inline script that updates the age, banner, CHECK and "ended" labels every 30 s from the viewer's clock, so a board that stops being rebuilt still goes out of date on screen. Pages built with --now (samples) keep a fixed clock.
2. A passed re-check time is labelled "re-check time passed, confirm on next pull" (the alert may not have ended); a passed ends/VTEC time is "ended, confirm on next pull". Both stay HOLD. HOLD zones with no end time (review) sort last among HOLDs.
3. job.py also rebuilds the board after a failed pull or write, from the unchanged table, so its age and banner keep moving. If the table was written but the board fails, exit code 4.
4. job.py gets ALERTS_FILE to replay a saved alerts file instead of the live pull (no NWS_USER_AGENT needed); refreshed_at and the board's clock are the file's time. This is how the 17 Dec sample is built.
5. The DAG mounts a board folder at /data/board (host path from NWS_BOARD_HOST_DIR; local default the repo's board/, which must be writable by uid 10001). board/index.html is gitignored; only dated samples are committed.
```

## Appendix: prompt that created zone_code_lookup.csv

> **Warning:** re-running this prompt rewrites section 4 of `NWS_API_NOTES.md` (and commits and pushes to main).

```text
Joe wants a small lookup that maps each roster zone to the codes the capture actually uses. Create zone_code_lookup.csv in the repo root (not in data/, so it gets committed) with one row per roster zone (30 rows): zone_id, county_name, county_ugc, same_code (FIPS with leading 0), forecast_zone_ugc (as used in the capture), roster_forecast_zone, source. Derive forecast_zone_ugc from the capture's zone-based alerts by pairing geocode.SAME with geocode.UGC in order (check against areaDesc order). Expected result: Madison IL ILZ059, St. Clair IL ILZ064, Monroe IL ILZ065; the Missouri ones match the roster; Lincoln (MOZ041) and Warren (MOZ062) aren't in the capture, so keep the roster value and mark source as "roster, unverified". Also update section 4 of NWS_API_NOTES.md: Joe decided forecast-zone codes can't be only a cross-check because watches and advisories carry only those, so the puller matches on county UGC, SAME and the lookup's forecast-zone code. Show me the table, then commit and push to main.
```
