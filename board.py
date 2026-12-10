"""Stage 4: the zone dispatch board.

Reads the table zone_decisions (read-only) from the DuckDB file and writes one
self-contained HTML page (no external CSS or JS) showing all 30 zones:
HOLD zones first, soonest hold end first; then GO zones.

Follows "HOLD / GO rules" and "Board freshness" in README.md:
  - board age = now - refreshed_at;
  - age > 60 minutes: red banner "Board out of date: last complete pull at <time>";
  - age > 120 minutes: no zone is GO; GO zones are shown as CHECK;
  - a HOLD whose end time has passed stays HOLD, labelled "ended, confirm on next pull"
    (a passed re-check time: "re-check time passed, confirm on next pull").

The page is correct when it is written, and a small inline script keeps the age,
the banner, CHECK and the "ended" labels up to date in the browser, so a board
that stops being rebuilt still goes out of date on screen. With --now the clock
is fixed (a saved sample) and the script does nothing.

Settings (environment variables):
    DB_PATH     default /data/zone_decisions.duckdb
    BOARD_PATH  default board/index.html next to this file

Usage:
    python board.py
    python board.py --out board/sample.html --now 2026-12-17T21:00:00Z
Exit codes: 0 ok, 1 missing/incomplete table (the old page is left as it was).
"""

from __future__ import annotations

import argparse
import html
import json
import os
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import duckdb

ROOT = Path(__file__).resolve().parent
DEFAULT_DB_PATH = "/data/zone_decisions.duckdb"
DEFAULT_BOARD_PATH = str(ROOT / "board" / "index.html")
EXPECTED_ZONES = 30
TABLE = "zone_decisions"
CHICAGO = ZoneInfo("America/Chicago")

STALE_AFTER = timedelta(minutes=60)    # one missed hourly pull
NO_GO_AFTER = timedelta(minutes=120)   # two missed pulls
ENDED_LABEL = "ended, confirm on next pull"
RECHECK_PASSED_LABEL = "re-check time passed, confirm on next pull"
TYPE_LABELS = {"ends": "ends", "vtec": "ends", "re-check": "re-check", "review": "review"}


class BoardError(Exception):
    pass


@dataclass
class Alert:
    event: str
    alert_id: str
    detail: str  # "until 21:45Z (ends)" / "review"


@dataclass
class Zone:
    zone_id: str
    name: str
    county: str
    decision: str                 # HOLD / GO, as stored
    hold_until: datetime | None   # aware UTC
    hold_type: str                # ends / re-check / review ("" for GO)
    hold_type_raw: str            # as stored (ends / vtec / re-check / review)
    alerts: list[Alert]
    cautions: list[Alert]
    shown: str = ""               # HOLD / GO / CHECK, after the freshness rules
    note: str = ""                # e.g. "ended, confirm on next pull"


@dataclass
class Board:
    now: datetime
    refreshed_at: datetime
    as_of: datetime | None
    zones: list[Zone]
    fixed_clock: bool
    age: timedelta = field(init=False)
    stale: bool = field(init=False)
    no_go: bool = field(init=False)

    def __post_init__(self):
        self.age = self.now - self.refreshed_at
        self.stale = self.age > STALE_AFTER
        self.no_go = self.age > NO_GO_AFTER


# ---------------------------------------------------------------- read

def parse_entries(value: str | None) -> list[Alert]:
    """decide.py's "event | id | until ...Z (type)" entries, separated by "; "."""
    out = []
    for entry in (value or "").split("; "):
        if not entry.strip():
            continue
        parts = [p.strip() for p in entry.split(" | ")]
        parts += [""] * (3 - len(parts))
        detail = parts[2]
        if detail.startswith("until "):  # "until 2026-12-17T21:45:00Z (ends)" -> "until 21:45Z (ends)"
            stamp, _, rest = detail[6:].partition(" ")
            try:
                t = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")
                detail = f"until {t:%H:%M}Z {rest}".strip()
            except ValueError:
                pass
        out.append(Alert(parts[0], parts[1], detail))
    return out


def utc(dt: datetime | None) -> datetime | None:
    return dt.replace(tzinfo=timezone.utc) if dt is not None else None


def load(db_path: Path) -> tuple[list[Zone], datetime, datetime | None]:
    """The zones, refreshed_at and as_of, read-only. Raises BoardError if the table isn't complete."""
    if not db_path.is_file():
        raise BoardError(f"DuckDB file not found: {db_path}")
    try:
        con = duckdb.connect(str(db_path), read_only=True)
    except duckdb.Error as exc:
        raise BoardError(f"cannot open {db_path} read-only: {exc}") from exc
    try:
        rows = con.execute(f"""
            SELECT zone_id, zone_name, county, decision,
                   hold_until_utc AT TIME ZONE 'UTC', hold_until_type,
                   holding_alerts, caution_flags,
                   as_of_utc AT TIME ZONE 'UTC', refreshed_at AT TIME ZONE 'UTC'
            FROM {TABLE} ORDER BY zone_id""").fetchall()
    except duckdb.Error as exc:
        raise BoardError(f"cannot read table {TABLE}: {exc}") from exc
    finally:
        con.close()

    ids = {r[0] for r in rows}
    if len(rows) != EXPECTED_ZONES or len(ids) != EXPECTED_ZONES:
        raise BoardError(f"{TABLE} has {len(rows)} rows / {len(ids)} zones, expected {EXPECTED_ZONES}")
    if any(r[3] not in ("HOLD", "GO") for r in rows):
        raise BoardError(f"{TABLE} has a decision other than HOLD / GO")

    zones = [Zone(zone_id=r[0], name=r[1], county=r[2] or "", decision=r[3], hold_until=utc(r[4]),
                  hold_type=TYPE_LABELS.get(r[5] or "", r[5] or "") if r[3] == "HOLD" else "",
                  hold_type_raw=r[5] or "", alerts=parse_entries(r[6]), cautions=parse_entries(r[7]))
             for r in rows]
    refreshed_at = max(utc(r[9]) for r in rows)
    as_ofs = [utc(r[8]) for r in rows if r[8] is not None]
    return zones, refreshed_at, (max(as_ofs) if as_ofs else None)


# ---------------------------------------------------------------- rules

def apply_rules(zones: list[Zone], refreshed_at: datetime, as_of: datetime | None,
                now: datetime, fixed_clock: bool = False) -> Board:
    """Freshness and hold-end rules, then the board order. Never turns a HOLD into GO."""
    board = Board(now=now, refreshed_at=refreshed_at, as_of=as_of, zones=[], fixed_clock=fixed_clock)
    for z in zones:
        z.note = ""
        if z.decision == "HOLD":
            z.shown = "HOLD"
            if z.hold_until is not None and now >= z.hold_until:
                z.note = RECHECK_PASSED_LABEL if z.hold_type == "re-check" else ENDED_LABEL
        else:
            z.shown = "CHECK" if board.no_go else "GO"
    far = datetime.max.replace(tzinfo=timezone.utc)
    holds = sorted((z for z in zones if z.decision == "HOLD"), key=lambda z: (z.hold_until or far, z.zone_id))
    gos = sorted((z for z in zones if z.decision != "HOLD"), key=lambda z: z.zone_id)
    board.zones = holds + gos
    return board


# ---------------------------------------------------------------- render

def fmt_utc(dt: datetime | None) -> str:
    return dt.astimezone(timezone.utc).strftime("%a %d %b %H:%M UTC") if dt else "-"


def fmt_chicago(dt: datetime | None) -> str:
    if not dt:
        return "-"
    local = dt.astimezone(CHICAGO)
    return local.strftime("%a %d %b ") + local.strftime("%I:%M %p").lstrip("0") + local.strftime(" %Z")


def fmt_age(age: timedelta) -> str:
    minutes = max(0, int(age.total_seconds() // 60))
    return f"{minutes} min" if minutes < 60 else f"{minutes // 60} h {minutes % 60:02d} min"


def ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


CSS = """
:root { --hold:#B00020; --go:#0057A8; --check:#FFC20A; --ink:#111; --muted:#555; --line:#d0d0d0; }
* { box-sizing: border-box; }
body { margin: 0; font: 14px/1.3 system-ui, -apple-system, "Segoe UI", Roboto, Arial, sans-serif; color: var(--ink); background: #fff; }
header { display: flex; flex-wrap: wrap; gap: 6px 28px; align-items: baseline; padding: 8px 14px; border-bottom: 2px solid var(--ink); }
header h1 { font-size: 20px; margin: 0; }
header .meta { font-size: 14px; }
header .meta b { font-size: 15px; }
.counts span { display: inline-block; margin-right: 10px; font-weight: 700; }
.banner { margin: 0; padding: 10px 14px; font-size: 20px; font-weight: 800; color: #fff; background: var(--hold); border-bottom: 4px solid #000; }
.banner small { display: block; font-size: 15px; font-weight: 600; }
.banner[hidden] { display: none; }
table { width: 100%; border-collapse: collapse; }
th, td { padding: 3px 8px; border-bottom: 1px solid var(--line); text-align: left; vertical-align: top; }
th { position: sticky; top: 0; background: #f2f2f2; font-size: 12px; text-transform: uppercase; letter-spacing: .03em; }
td.when { white-space: nowrap; }
.badge { display: inline-block; min-width: 76px; padding: 3px 8px; border-radius: 4px; font-size: 17px; font-weight: 900;
         letter-spacing: .06em; text-align: center; border: 2px solid transparent; }
tr.hold .badge  { background: var(--hold); color: #fff; }
tr.go .badge    { background: var(--go); color: #fff; }
tr.check .badge { background: var(--check); color: #000; border: 2px dashed #000; }
tr.hold td:first-child  { box-shadow: inset 8px 0 0 var(--hold); }
tr.go td:first-child    { box-shadow: inset 8px 0 0 var(--go); }
tr.check td:first-child { box-shadow: inset 8px 0 0 var(--check); }
td:first-child { padding-left: 14px; }
.note { display: block; margin-top: 2px; padding: 1px 5px; background: #000; color: #fff; font-weight: 700; font-size: 12px; }
.note:empty { display: none; }
.zone { font-weight: 700; white-space: nowrap; }
.list { margin: 0; padding: 0; list-style: none; }
.list li { white-space: nowrap; }
.list .d { color: var(--muted); }
.none { color: var(--muted); }
.sep td { background: #eee; font-weight: 700; font-size: 12px; text-transform: uppercase; padding: 2px 14px; }
footer { padding: 6px 14px; color: var(--muted); font-size: 12px; }
"""

SCRIPT = """
(function () {
  var b = document.body;
  if (b.getAttribute('data-clock') === 'fixed') return;
  var refreshed = Number(b.getAttribute('data-refreshed'));
  var STALE = %(stale)d, NOGO = %(nogo)d;
  function fmtAge(min) { return min < 60 ? min + ' min' : Math.floor(min / 60) + ' h ' + ('0' + (min %% 60)).slice(-2) + ' min'; }
  function tick() {
    var now = Date.now(), ageMs = now - refreshed, min = Math.max(0, Math.floor(ageMs / 60000));
    var stale = ageMs > STALE, nogo = ageMs > NOGO;
    document.getElementById('age').textContent = fmtAge(min);
    document.getElementById('stale').hidden = !stale;
    document.getElementById('nogo').hidden = !nogo;
    var rows = document.querySelectorAll('tr[data-decision]');
    var go = 0, check = 0;
    for (var i = 0; i < rows.length; i++) {
      var tr = rows[i], d = tr.getAttribute('data-decision');
      if (d === 'GO') {
        tr.className = nogo ? 'check' : 'go';
        tr.querySelector('.badge').textContent = nogo ? 'CHECK' : 'GO';
        if (nogo) check++; else go++;
      } else {
        var until = tr.getAttribute('data-until');
        var note = tr.querySelector('.note');
        note.textContent = (until && now >= Number(until)) ? tr.getAttribute('data-passed') : '';
      }
    }
    document.getElementById('n-go').textContent = go;
    document.getElementById('n-check').textContent = check;
    document.getElementById('c-go').hidden = go === 0;
    document.getElementById('c-check').hidden = check === 0;
  }
  tick();
  setInterval(tick, 30000);
})();
"""


def render_alerts(alerts: list[Alert]) -> str:
    if not alerts:
        return '<span class="none">none</span>'
    items = "".join(
        f'<li title="{html.escape(a.alert_id)}">{html.escape(a.event)}'
        f'{" <span class=d>" + html.escape(a.detail) + "</span>" if a.detail else ""}</li>'
        for a in alerts)
    return f'<ul class="list">{items}</ul>'


def render_row(z: Zone) -> str:
    attrs = f'class="{z.shown.lower()}" data-decision="{z.decision}"'
    if z.decision == "HOLD" and z.hold_until is not None:
        passed = RECHECK_PASSED_LABEL if z.hold_type == "re-check" else ENDED_LABEL
        attrs += f' data-until="{ms(z.hold_until)}" data-passed="{html.escape(passed)}"'
    type_cell = html.escape(z.hold_type) if z.hold_type else '<span class="none">-</span>'
    if z.hold_type_raw == "vtec":
        type_cell += ' <span class="none">(VTEC end)</span>'
    if z.decision == "HOLD" and z.hold_until is None:
        when_utc = when_chi = '<span class="none">no end time: review</span>'
    else:
        when_utc, when_chi = html.escape(fmt_utc(z.hold_until)), html.escape(fmt_chicago(z.hold_until))
    if z.decision == "HOLD":
        when_utc += f'<span class="note">{html.escape(z.note)}</span>'
    return (f"<tr {attrs}>"
            f'<td><span class="badge">{z.shown}</span></td>'
            f'<td class="zone">{html.escape(z.zone_id)}</td>'
            f"<td>{html.escape(z.name)}</td>"
            f"<td>{html.escape(z.county)}</td>"
            f'<td class="when">{when_utc}</td>'
            f'<td class="when">{when_chi}</td>'
            f"<td>{type_cell}</td>"
            f"<td>{render_alerts(z.alerts)}</td>"
            f"<td>{render_alerts(z.cautions)}</td>"
            "</tr>")


def render(board: Board) -> str:
    holds = [z for z in board.zones if z.decision == "HOLD"]
    others = [z for z in board.zones if z.decision != "HOLD"]
    n_go = sum(z.shown == "GO" for z in others)
    n_check = sum(z.shown == "CHECK" for z in others)
    refreshed_txt = f"{fmt_utc(board.refreshed_at)} ({fmt_chicago(board.refreshed_at)})"
    hidden = lambda flag: "" if flag else " hidden"
    head = ("<tr><th>Decision</th><th>Zone</th><th>Name</th><th>County</th><th>Hold until (UTC)</th>"
            "<th>Hold until (America/Chicago)</th><th>Hold type</th><th>Triggering alerts</th>"
            "<th>Caution flags</th></tr>")
    body = []
    if holds:
        body.append(f'<tr class="sep"><td colspan="9">HOLD: {len(holds)} zones, soonest hold end first</td></tr>')
        body += [render_row(z) for z in holds]
    if others:
        body.append(f'<tr class="sep"><td colspan="9">GO / CHECK: {len(others)} zones</td></tr>')
        body += [render_row(z) for z in others]
    clock = (f"Sample: clock fixed at {html.escape(fmt_utc(board.now))}; this page does not update."
             if board.fixed_clock else
             f"Page built {html.escape(fmt_utc(board.now))}. Age, banner, CHECK and ended labels update every "
             "30 s from this device's clock; the decisions change only when the hourly job rebuilds the page.")
    script = SCRIPT % {"stale": STALE_AFTER.total_seconds() * 1000, "nogo": NO_GO_AFTER.total_seconds() * 1000}
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Zone dispatch board: HOLD / GO</title>
<style>{CSS}</style>
</head>
<body data-refreshed="{ms(board.refreshed_at)}" data-clock="{'fixed' if board.fixed_clock else 'live'}">
<div id="stale" class="banner" role="alert"{hidden(board.stale)}>Board out of date: last complete pull at {html.escape(refreshed_txt)}
<small id="nogo"{hidden(board.no_go)}>Over 120 minutes old: no zone is GO from this data. GO zones are shown as CHECK.</small></div>
<header>
<h1>Zone dispatch board</h1>
<div class="meta">Refreshed: <b>{html.escape(fmt_utc(board.refreshed_at))}</b> ({html.escape(fmt_chicago(board.refreshed_at))})</div>
<div class="meta">Board age: <b id="age">{fmt_age(board.age)}</b></div>
<div class="meta">NWS data as of: {html.escape(fmt_utc(board.as_of))}</div>
<div class="meta counts"><span>HOLD {len(holds)}</span><span id="c-go"{hidden(n_go)}>GO <span id="n-go">{n_go}</span></span><span id="c-check"{hidden(n_check)}>CHECK <span id="n-check">{n_check}</span></span></div>
</header>
<table>
<thead>{head}</thead>
<tbody>
{chr(10).join(body)}
</tbody>
</table>
<footer>HOLD = do not dispatch until the hold ends and a fresh pull confirms it. GO = dispatch; read the caution flags.
CHECK = data over 120 minutes old: confirm before dispatching. Hold type: ends = the alert's end time;
re-check = only an expiry time, the zone stays HOLD until a fresh pull no longer shows the alert; review = no end time, check by hand.
Hover an alert for its NWS id. {clock}</footer>
<script>{script}</script>
</body>
</html>
"""


# ---------------------------------------------------------------- build

def write_atomic(path: Path, text: str) -> None:
    """Write next to the target, then rename, so a reader never sees half a page."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".board-", suffix=".html", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def build(db_path: Path, out_path: Path, now: datetime | None = None) -> Board:
    """Read the table, apply the rules and write the page. With `now` the page's clock is fixed."""
    zones, refreshed_at, as_of = load(Path(db_path))
    board = apply_rules(zones, refreshed_at, as_of, now or datetime.now(timezone.utc).replace(microsecond=0),
                        fixed_clock=now is not None)
    write_atomic(Path(out_path), render(board))
    return board


def parse_time(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise argparse.ArgumentTypeError(f"time needs a UTC offset or Z: {value!r}")
    return dt.astimezone(timezone.utc)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", type=Path, default=Path(os.environ.get("DB_PATH") or DEFAULT_DB_PATH),
                    help="DuckDB file (default: $DB_PATH or /data/zone_decisions.duckdb)")
    ap.add_argument("--out", type=Path, default=Path(os.environ.get("BOARD_PATH") or DEFAULT_BOARD_PATH),
                    help="output page (default: $BOARD_PATH or board/index.html)")
    ap.add_argument("--now", type=parse_time, help="fix the clock (e.g. for a saved sample)")
    args = ap.parse_args(argv)
    try:
        board = build(args.db, args.out, args.now)
    except BoardError as exc:
        print(f"ERROR: {exc}; board not written", file=sys.stderr)
        return 1
    shown = [z.shown for z in board.zones]
    print(f"wrote {args.out}: HOLD={shown.count('HOLD')} GO={shown.count('GO')} CHECK={shown.count('CHECK')} "
          f"refreshed_at={board.refreshed_at:%Y-%m-%dT%H:%M:%SZ} age={fmt_age(board.age)}"
          f"{' OUT OF DATE' if board.stale else ''}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
