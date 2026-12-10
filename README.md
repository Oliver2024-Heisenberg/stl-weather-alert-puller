# stl-weather-alert-puller
Pulls NWS weather alerts and matches them to St. Louis delivery zones

## Setup (Windows)

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

## Run

```powershell
.venv\Scripts\python.exe puller.py
```

## Docs

- [NWS API notes](NWS_API_NOTES.md): endpoint, headers, pagination, area codes, fields, time rules, retry rule, and open questions.
