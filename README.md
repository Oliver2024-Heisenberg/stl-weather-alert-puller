# stl-weather-alert-puller
Pulls NWS weather alerts and matches them to St. Louis delivery zones

## Setup (Windows)

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

## Run

```powershell
# Live pull from api.weather.gov (set a team contact for the User-Agent)
$env:NWS_CONTACT = "team-mailbox@example.com"
.venv\Scripts\python.exe puller.py

# Offline: replay the recorded capture, using its captured_at as "now"
.venv\Scripts\python.exe puller.py --capture data/nws_alerts_capture.json
```

Output is `zone_alerts.csv`, with at least one row for each of the 30 roster zones: one row per active alert, or a `no active alert` row. Zones are matched only on county UGC, SAME, or the forecast-zone code in `zone_code_lookup.csv`. The puller doesn't decide HOLD/GO.

- **Retries:** follows the rule in the notes (§7). If a live pull fails, the last good live pull (`.cache/last_good_live_pull.json`) is rewritten with `is_stale=true`, and the exit code is 2. If there's no previous pull, each zone gets a `NO DATA` row instead.
- **Message filtering:** only `status=Actual` messages count. Updates replace the messages they reference, and Cancels remove them.
- **Re-check-by:** an alert whose only end time is `expires` (re-check-by) stays listed until a newer pull drops it.
- **Log:** `puller.log` (gitignored).

## HOLD / GO rules

1. Matching: an alert covers a zone if, checked in this order: (a) its SAME code matches the zone's county FIPS (with a leading 0); (b) its UGC matches the zone's county code; or (c) its UGC matches the zone's forecast-zone code from zone_code_lookup.csv only (never the roster's forecast-zone code). Never use areaDesc. Only status Actual counts; an Update replaces the older version of the same alert; a Cancel removes it. If an alert has a UGC code that matches none of our zones, list it in the run summary so it can be checked.
2. Time: convert every time to UTC before comparing. "Now" is the snapshot's updated time, or captured_at for the recorded capture (which has no updated field). An alert is active if it has started (onset, else effective) and has not ended.
3. Which alerts hold: HOLD for Tornado Warning, Severe Thunderstorm Warning, Flash Flood Warning, Extreme Wind Warning, High Wind Warning, Ice Storm Warning, Blizzard Warning. GO with a caution flag for Tornado Watch, Severe Thunderstorm Watch, Wind Advisory, Flood Advisory, Special Weather Statement. Ignore Hazardous Weather Outlook. Any other event type: HOLD for review.
4. Hold end: use ends; if ends is null, use the VTEC end (ignore an all-zero end); if neither exists, use expires as a re-check time, and the zone stays HOLD until a fresh pull shows the alert is gone; if both are null, HOLD for review.
5. Several holding alerts: the zone holds until the latest end among them. Watches and advisories don't extend a hold; they stay as caution flags.
6. Output: one row per zone with decision, hold_until_utc, hold_until_type (ends / re-check / review), every triggering alert, caution flags and as_of_utc.

## Zone decisions

Stage 2 applies the HOLD / GO rules above, using DuckDB, and writes `zone_decisions.csv` with one row per zone (30 rows).

```powershell
# Default input: data/nws_alerts_snapshot_2026-11-30.json ("now" = its updated time)
.venv\Scripts\python.exe decide.py

# Any other alerts file, e.g. the recorded capture ("now" = its captured_at)
.venv\Scripts\python.exe decide.py --alerts data/nws_alerts_capture.json

# Tests (decide.py and job.py)
.venv\Scripts\python.exe -m unittest discover -s tests -v
```

The summary prints:
- the HOLD and GO counts;
- each HOLD zone with its end time;
- ignored alerts with the reason;
- UGC codes that match none of our zones, for alerts that matched at least one of them.

## Docker job (Stage 3)

`job.py` is the hourly job inside the image `last-mile/nws-tornado-hold-go`. Each run does a live pull (puller.py's logic), then the HOLD / GO decision (decide.py's logic), and writes the table `zone_decisions` (30 rows, one per `zone_id`, plus `refreshed_at` in UTC) into `/data/zone_decisions.duckdb`.

```bash
# One-time: your settings, never committed and never in the image
echo 'NWS_USER_AGENT="(last-mile-data-eng, team-mailbox@example.com)"' > .env

docker build -t last-mile/nws-tornado-hold-go .
docker run --rm --env-file .env \
  -v "$PWD/data:/data" \
  -v "$PWD/data/amazon_stl_delivery_zones.csv:/data/amazon_stl_delivery_zones.csv:ro" \
  last-mile/nws-tornado-hold-go
```

Settings are environment variables only:

| Variable | Default | |
|---|---|---|
| `NWS_USER_AGENT` | none: the job exits with an error if missing | Sent as the User-Agent header. Logs show only the part before the comma. |
| `ROSTER_PATH` | `/data/amazon_stl_delivery_zones.csv` | Mount it read-only. The job never writes to it. |
| `DB_PATH` | `/data/zone_decisions.duckdb` | |
| `LOOKUP_PATH` | `/app/zone_code_lookup.csv` (in the image) | |
| `NWS_API_URL` | `https://api.weather.gov/alerts/active` | |

- **Safe writes:** the 30 new rows are built and checked first, then the table is replaced inside one transaction. Running twice still gives exactly 30 rows.
- **Failed pull:** on a timeout, HTTP error, cut-off response or missing page (after the retry rule), the job exits non-zero and leaves the previous table and its `refreshed_at` as they were. Exit codes: 1 bad settings or input, 2 pull failed, 3 decide/write failed.
- **Logs:** stdout, with UTC times. The container runs as uid 10001, so `data/` must be writable by it (or add `--user "$(id -u):$(id -g)"`).
- `puller.py` still reads `NWS_CONTACT` / `--contact`.

## Hourly schedule

The DAG `dags/nws_tornado_hold_go_hourly.py` runs the image every hour on the hour (UTC) with Airflow's DockerOperator: retries 2 (5 minutes apart), 20-minute timeout, one run at a time, no catch-up. It mounts only two files: the roster (read-only) at `/data/amazon_stl_delivery_zones.csv` and the DuckDB file at `/data/zone_decisions.duckdb`. Their host paths come from `NWS_ROSTER_HOST_PATH` and `NWS_DUCKDB_HOST_PATH`, and `NWS_USER_AGENT` comes from the Airflow environment as a private variable, so the UI never shows it. The DuckDB file must already exist: run the image once by hand first (see above).

Run Airflow locally (Codespace; Airflow 3.4 standalone, Docker socket mounted, `NWS_USER_AGENT` read from `.env`):

```bash
docker build -t last-mile/nws-tornado-hold-go .
export DOCKER_GID=$(stat -c %g /var/run/docker.sock)     # lets Airflow use the Docker socket
docker compose -f docker-compose.airflow.yml up -d       # UI on port 8080

# Admin login (generated; shown only in your terminal, never committed)
docker compose -f docker-compose.airflow.yml exec airflow cat /opt/airflow/simple_auth_manager_passwords.json.generated

# DAG tests (need Airflow, so they run in the container; they skip in .venv)
docker compose -f docker-compose.airflow.yml exec airflow python -m unittest discover -s /opt/airflow/tests -p test_dag.py -v

# Start the schedule and trigger once by hand
docker compose -f docker-compose.airflow.yml exec airflow airflow dags unpause nws_tornado_hold_go_hourly
docker compose -f docker-compose.airflow.yml exec airflow airflow dags trigger nws_tornado_hold_go_hourly
docker compose -f docker-compose.airflow.yml exec airflow airflow dags list-runs nws_tornado_hold_go_hourly

docker compose -f docker-compose.airflow.yml down        # stop; Airflow's state is discarded
```

- Unpausing also starts one scheduled run for the latest full hour; earlier hours are not caught up.
- **Task log:** in the UI (DAG -> run -> `pull_decide_write` -> Logs), or in the container under `/opt/airflow/logs/dag_id=nws_tornado_hold_go_hourly/run_id=<run>/task_id=pull_decide_write/attempt=<n>.log` (JSON lines). The job's stdout appears there line by line.
- [`run_logs/manual_trigger.log`](run_logs/manual_trigger.log) is the log of the first manual trigger, converted to plain text.

## Board freshness

Dispatchers see an out-of-date warning as soon as `refreshed_at` is more than 60 minutes old (one missed hourly pull). After two missed pulls (over 120 minutes), no zone is treated as GO from that data.

## Docs

- [NWS API notes](NWS_API_NOTES.md): endpoint, headers, pagination, area codes, fields, time rules, retry rule, and open questions.
- [Puller prompt](PROMPT.md): the exact prompts that produced `puller.py` and `zone_code_lookup.csv`, and how to re-run them.
