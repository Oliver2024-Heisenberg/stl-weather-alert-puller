"""Stage 3: the hourly job run by the Docker image.

One run = a live pull (puller.py's logic) -> HOLD / GO decisions (decide.py's
logic) -> the table zone_decisions (one row per zone, plus refreshed_at) in a
DuckDB file. The previous table is replaced in one transaction, and only after
the new rows are complete; a failed or incomplete pull leaves it untouched.

Settings come from environment variables only:
    NWS_USER_AGENT  required, sent as the User-Agent header,
                    e.g. "(last-mile-data-eng, team-mailbox@example.com)"
    ROSTER_PATH     default /data/amazon_stl_delivery_zones.csv (read only, never written)
    DB_PATH         default /data/zone_decisions.duckdb
    LOOKUP_PATH     default zone_code_lookup.csv next to this file
    NWS_API_URL     default https://api.weather.gov/alerts/active

Exit codes: 0 ok, 1 bad settings or input, 2 pull failed/incomplete, 3 decide or write failed.
Logs go to stdout with UTC timestamps. The contact part of NWS_USER_AGENT is never logged.
"""

from __future__ import annotations

import logging
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import duckdb

import decide
import puller

APP_DIR = Path(__file__).resolve().parent
DEFAULTS = {
    "ROSTER_PATH": "/data/amazon_stl_delivery_zones.csv",
    "DB_PATH": "/data/zone_decisions.duckdb",
    "LOOKUP_PATH": str(APP_DIR / "zone_code_lookup.csv"),
    "NWS_API_URL": puller.API_URL,
}
TABLE = "zone_decisions"
EXPECTED_ZONES = decide.EXPECTED_ZONES

EXIT_OK, EXIT_CONFIG, EXIT_PULL, EXIT_WRITE = 0, 1, 2, 3

TABLE_DDL = f"""
CREATE TABLE {TABLE} (
    zone_id         VARCHAR PRIMARY KEY,
    zone_name       VARCHAR NOT NULL,
    county          VARCHAR,
    decision        VARCHAR NOT NULL CHECK (decision IN ('HOLD', 'GO')),
    hold_until_utc  TIMESTAMPTZ,
    hold_until_type VARCHAR,
    holding_alerts  VARCHAR,
    caution_flags   VARCHAR,
    as_of_utc       TIMESTAMPTZ NOT NULL,
    refreshed_at    TIMESTAMPTZ NOT NULL
)"""
COLUMNS = ["zone_id", "zone_name", "county", "decision", "hold_until_utc", "hold_until_type",
           "holding_alerts", "caution_flags", "as_of_utc", "refreshed_at"]

log = logging.getLogger("job")


class ConfigError(Exception):
    pass


class WriteFailed(Exception):
    pass


# ---------------------------------------------------------------- settings and logging

def redact_user_agent(ua: str) -> str:
    """'(app, contact)' -> '(app, <contact hidden>)'. Never returns the contact part."""
    m = re.match(r"^\(\s*([^,()]*?)\s*,", ua)
    return f"({m.group(1)}, <contact hidden>)" if m else "<hidden>"


class RedactFilter(logging.Filter):
    """Belt and braces: strip the User-Agent and its contact part from every log line."""

    def __init__(self, secrets: list[str]):
        super().__init__()
        self.secrets = sorted({s for s in secrets if s}, key=len, reverse=True)

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        for s in self.secrets:
            msg = msg.replace(s, "<contact hidden>")
        record.msg, record.args = msg, None
        return True


def setup_logging(secrets: list[str]) -> None:
    handler = logging.StreamHandler(sys.stdout)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s", datefmt="%Y-%m-%dT%H:%M:%SZ")
    fmt.converter = time.gmtime  # log times in UTC
    handler.setFormatter(fmt)
    handler.addFilter(RedactFilter(secrets))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(logging.INFO)


def contact_parts(ua: str) -> list[str]:
    """The raw header and its contact part, for redaction."""
    m = re.match(r"^\(\s*[^,()]*?\s*,\s*(.*?)\s*\)?\s*$", ua)
    return [ua] + ([m.group(1)] if m and m.group(1) else [])


def env_value(env: dict[str, str], key: str) -> str:
    """Trimmed value; one pair of surrounding quotes is dropped (docker --env-file keeps them)."""
    v = (env.get(key) or "").strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        v = v[1:-1].strip()
    return v


def load_settings(env: dict[str, str]) -> dict[str, str]:
    ua = env_value(env, "NWS_USER_AGENT")
    if not ua:
        raise ConfigError('NWS_USER_AGENT is not set; e.g. NWS_USER_AGENT="(last-mile-data-eng, team-mailbox@example.com)"')
    settings = {"NWS_USER_AGENT": ua}
    for key, default in DEFAULTS.items():
        settings[key] = env_value(env, key) or default
    if Path(settings["DB_PATH"]).resolve() == Path(settings["ROSTER_PATH"]).resolve():
        raise ConfigError("DB_PATH must not be the roster file")
    return settings


# ---------------------------------------------------------------- steps

def to_ts(value: str) -> datetime | None:
    """decide.py's 'YYYY-MM-DDTHH:MM:SSZ' strings -> aware UTC datetimes."""
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc) if value else None


def build_rows(decisions: list[dict], refreshed_at: datetime, expected: int) -> list[tuple]:
    """The complete new table, in memory. Raises WriteFailed if it is not exactly one row per zone."""
    ids = [d["zone_id"] for d in decisions]
    if len(ids) != expected or len(set(ids)) != expected:
        raise WriteFailed(f"expected {expected} distinct zones, got {len(ids)} rows / {len(set(ids))} zones")
    rows = []
    for d in decisions:
        rows.append((
            d["zone_id"], d["zone_name"], d["county"] or None, d["decision"],
            to_ts(d["hold_until_utc"]), d["hold_until_type"] or None,
            d["holding_alerts"] or None, d["caution_flags"] or None,
            to_ts(d["as_of_utc"]), refreshed_at,
        ))
    return rows


def replace_table(db_path: Path, rows: list[tuple], expected: int) -> None:
    """Stage the rows, then swap the table inside one transaction. On any error nothing changes."""
    con = duckdb.connect(str(db_path))
    try:
        con.execute("SET TimeZone = 'UTC'")
        # Staging table has the same constraints, so bad rows fail here, before the old table is touched.
        con.execute(TABLE_DDL.replace(f"CREATE TABLE {TABLE}", "CREATE TEMP TABLE staged"))
        con.executemany(f"INSERT INTO staged VALUES ({', '.join('?' * len(COLUMNS))})", rows)

        con.execute("BEGIN TRANSACTION")
        try:
            con.execute(f"DROP TABLE IF EXISTS {TABLE}")
            con.execute(TABLE_DDL)
            con.execute(f"INSERT INTO {TABLE} SELECT {', '.join(COLUMNS)} FROM staged")
            n, distinct = con.execute(f"SELECT count(*), count(DISTINCT zone_id) FROM {TABLE}").fetchone()
            if n != expected or distinct != expected:
                raise WriteFailed(f"table would have {n} rows / {distinct} zones, expected {expected}")
            con.execute("COMMIT")
        except BaseException:
            con.execute("ROLLBACK")
            raise
    finally:
        con.close()


def run(settings: dict[str, str]) -> int:
    ua = settings["NWS_USER_AGENT"]
    roster, lookup, db_path = Path(settings["ROSTER_PATH"]), Path(settings["LOOKUP_PATH"]), Path(settings["DB_PATH"])
    log.info("start: roster=%s lookup=%s db=%s api=%s user_agent=%s",
             roster, lookup, db_path, settings["NWS_API_URL"], redact_user_agent(ua))

    for p in (roster, lookup):
        if not p.is_file():
            log.error("input file not found: %s", p)
            return EXIT_CONFIG
    try:
        zones = puller.load_zones(roster, lookup)
    except SystemExit as exc:  # load_zones reports bad input this way
        log.error("bad roster/lookup: %s", exc)
        return EXIT_CONFIG
    if len(zones) != EXPECTED_ZONES:
        log.error("roster has %d zones, expected %d", len(zones), EXPECTED_ZONES)
        return EXIT_CONFIG
    codes = puller.query_codes(zones)
    log.info("%d zones; querying %d codes", len(zones), len(codes))

    # 1. Live pull. Any timeout, HTTP error, cut-off body or missing page fails the whole pull.
    try:
        features, fetched_at = puller.fetch_live(codes, None, user_agent_header=ua, api_url=settings["NWS_API_URL"])
    except puller.PullFailed as exc:
        log.error("PULL FAILED, table %s left unchanged: %s", TABLE, exc)
        return EXIT_PULL
    log.info("pulled %d features; fetched_at=%s", len(features), puller.fmt(fetched_at))

    # 2. Decide, and 3. replace the table.
    try:
        res = decide.run(roster, lookup, {"updated": puller.fmt(fetched_at), "features": features})
        refreshed_at = datetime.now(timezone.utc).replace(microsecond=0)
        rows = build_rows(res.decisions, refreshed_at, EXPECTED_ZONES)
        replace_table(db_path, rows, EXPECTED_ZONES)
    except (WriteFailed, duckdb.Error, OSError, ValueError, SystemExit) as exc:
        log.error("DECIDE/WRITE FAILED, table %s left unchanged: %s: %s", TABLE, type(exc).__name__, exc)
        return EXIT_WRITE

    holds = sum(d["decision"] == "HOLD" for d in res.decisions)
    log.info("wrote %d rows to %s.%s: HOLD=%d GO=%d as_of=%s refreshed_at=%s",
             len(rows), db_path.name, TABLE, holds, len(rows) - holds,
             puller.fmt(fetched_at), puller.fmt(refreshed_at))
    for d in res.decisions:
        if d["decision"] == "HOLD":
            log.info("HOLD %s %s until %s (%s)", d["zone_id"], d["zone_name"], d["hold_until_utc"] or "-", d["hold_until_type"])
    return EXIT_OK


def main(env: dict[str, str] | None = None) -> int:
    env = dict(os.environ if env is None else env)
    ua = env_value(env, "NWS_USER_AGENT")
    setup_logging(contact_parts(ua) if ua else [])
    try:
        settings = load_settings(env)
    except ConfigError as exc:
        log.error("%s", exc)
        return EXIT_CONFIG
    return run(settings)


if __name__ == "__main__":
    sys.exit(main())
