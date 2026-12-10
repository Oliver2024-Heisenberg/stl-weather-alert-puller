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

## Docs

- [NWS API notes](NWS_API_NOTES.md): endpoint, headers, pagination, area codes, fields, time rules, retry rule, and open questions.
- [Puller prompt](PROMPT.md): the exact prompts that produced `puller.py` and `zone_code_lookup.csv`, and how to re-run them.
