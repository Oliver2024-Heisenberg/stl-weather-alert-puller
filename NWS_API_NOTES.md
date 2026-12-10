# NWS API Notes

Notes for the STL weather alert puller. Checked on 2026-12-10 against:

- https://www.weather.gov/documentation/services-web-api (API overview)
- https://www.weather.gov/documentation/services-web-alerts (alerts overview / FAQ)
- https://api.weather.gov/openapi.json (the spec: the source of truth for parameters)
- Live calls to `api.weather.gov` (zone lookups and test queries; results below)

Items marked **Differs** disagree with our original assumptions.

---

## 1. Endpoint: `GET /alerts/active` with the `zone` filter

```
GET https://api.weather.gov/alerts/active?zone=MOC510,MOZ064,ILC119,ILZ100
```

- `zone` takes an **array** of UGC IDs, comma-separated. The spec says it accepts both **forecast (`..Z###`) and county (`..C###`)** codes, so one request can mix them.
- `zone` **cannot be combined** with `area`, `point`, `region` or `region_type`. Tested: `?area=MO&zone=MOZ065` returns
  `400 Bad Request: "parameters may not be used together: area, zone"`.
- Each ID must match the spec regex `^(state or marine prefix)[CZ]\d{3}$`. A malformed code such as `MOZ65` causes a **400 error for the whole request**, so validate codes before sending.
- If nothing is active, you get **200** with `"features": []` (tested). An empty list is normal, not an error.
- Other useful filters on the same endpoint: `status`, `message_type` (alert/update/cancel), `event`, `code`, `urgency`, `severity`, `certainty`.
- `/alerts/active/zone/{zoneId}` also exists, but it takes only one zone. The query parameter is better for our list.
- **Differs (minor):** The docs say `/alerts/active` is handled internally as `/alerts?active=true`. The spec also lists a `301` response ("certain common queries may be redirected"), so the HTTP client must follow redirects. `requests` does this by default.

Why not `area=MO,IL`: it returns every alert in both states. The capture shows alerts from NWS Lincoln IL for Champaign, Sangamon and Macon, plus Boone MO, none of which we serve. It also needed 2 pages for 18 features.

## 2. Required headers

```
User-Agent: (stl-weather-alert-puller, <contact email>)
Accept: application/geo+json
```

- **No API key.** Correct for now. The spec lists two security schemes, `userAgent` **or** `apiKeyAuth`, and the docs say the User-Agent *"will be replaced with an API key in the future."* Keep auth in one place so a key can be added later.
- **Differs:** The docs make the User-Agent **required**, but its content is free-form (*"This string can be anything"*). Contact info (website or email) is **recommended, not required**, so NWS can reach you during a security event. We should still include it. The docs' example format is `(myweatherapp.com, contact@myweatherapp.com)`. Use a team mailbox, not a personal address.
- **Accept:** GeoJSON (`application/geo+json`) is the usual default. Note that the alerts page says the default is JSON-LD (`application/ld+json`), which differs, so **always send `Accept: application/geo+json` explicitly**. Other formats: `application/cap+xml` (CAP v1.2, single alert) and `application/atom+xml` (index).

**Rate limits (not in your list):** The limit isn't published. The alerts FAQ says to poll **no more than once every 30 seconds**. Requests over the limit get an error, and the limit usually clears within about 5 seconds. Repeated abuse can lead to a permanent ban.

## 3. Pagination

The spec's `AlertCollection` has an optional `pagination` object. Its `PaginationInfo` has a required `next` field (a URI). The loop:

```python
url, params = "https://api.weather.gov/alerts/active", {"zone": ",".join(codes)}
features = []
while url:
    r = session.get(url, params=params, timeout=30)
    r.raise_for_status()
    body = r.json()
    features += body["features"]
    url = (body.get("pagination") or {}).get("next")
    params = None  # next already carries the full query, including the cursor
```

- Stop when `pagination` is missing, **not** when `features` is empty.
- **Differs:** In the spec, `limit` (1–500, default 500) and `cursor` are documented only on **`/alerts`**, not on `/alerts/active`. The capture still shows `/alerts/active` returning `pagination.next` with a `&cursor=...` (page 1: 10 features, page 2: 8 features, no `pagination`). So the loop above is required. Just don't build cursor URLs yourself; use `next` exactly as given.
- A live zone-filtered query with no matches returned no `pagination` key at all. That's expected.

## 4. Area codes

| Code | Format | Example (St. Louis City) | Where it appears |
|---|---|---|---|
| County UGC | `SS` + `C` + 3-digit county FIPS | `MOC510` | `geocode.UGC`, `affectedZones` (`/zones/county/...`) |
| Forecast-zone UGC | `SS` + `Z` + 3-digit zone number | `MOZ064` | `geocode.UGC`, `affectedZones` (`/zones/forecast/...`) |
| SAME | `0` + 5-digit state+county FIPS | `029510` | `geocode.SAME` |

- **County UGC numbers equal the county FIPS. Forecast-zone numbers do not.** Zone numbers are set by NWS and must be looked up. You can't derive them.
- One alert uses **either** county codes **or** zone codes in `geocode.UGC`. In the capture, warnings (Tornado, Severe Thunderstorm) use county `C` codes, while Watch, Wind Advisory and Special Weather Statement use `Z` codes. **Query with both** each county's `C` and `Z` code.
- `geocode.SAME` is filled in for both kinds and maps back to the county. That makes it a useful second key for matching (`"0" + county_fips`).

### Looking a code up with `/zones`

```
GET /zones/forecast/ILZ100                               -> name, state, cwa (forecast office)
GET /zones?point=38.8114,-89.9532&type=forecast,county   -> the zone(s) covering a lat/lon
GET /zones?area=IL&type=forecast                         -> all IL forecast zones
```

For a point lookup, the `public` zone in the response is the forecast zone. The spec's `/zones` also accepts an `effective` date. Zones before 2026-04-16 came back as "Zone Does Not Exist", so the API has no older zone history to check against.

### What matches everywhere

**County UGC codes and SAME codes agree across the roster, the capture and the live API**, for all 10 counties. SAME is always `"0" + county_fips`. These are the codes we can rely on now.

### DECISION (Joe): match on county UGC, SAME and the lookup's forecast-zone code

Forecast-zone codes **can't be only a cross-check**. Watches and advisories carry **only** `Z` codes in `geocode.UGC`; in the capture, that's the Tornado Watch, both Wind Advisories and the Special Weather Statement. So the puller matches an alert to a roster zone when **any** of these hit:

1. `geocode.UGC` contains the zone's **county UGC** (e.g. `ILC119`)
2. `geocode.SAME` contains the zone's **SAME code** (e.g. `017119`)
3. `geocode.UGC` contains the zone's **forecast-zone code from [`zone_code_lookup.csv`](zone_code_lookup.csv)** (e.g. `ILZ059`)

`zone_code_lookup.csv` (repo root, one row per roster zone, 30 rows) holds the codes the **capture** actually uses:

- **How it was built:** for each zone-based alert in the capture, `geocode.SAME[i]` was paired with `geocode.UGC[i]`. Each pairing was checked against the `i`-th `areaDesc` name and against every other alert, and none conflicted.
- **Result:** Madison IL → `ILZ059`, St. Clair IL → `ILZ064`, Monroe IL → `ILZ065`. These differ from the roster's ILZ099/100/101. All Missouri codes from the capture match the roster.
- **Lincoln (`MOZ041`) and Warren (`MOZ062`)** aren't in the capture, so they keep the roster value with `source = "roster, unverified"`.
- `zone_roster.csv` is **unchanged**.

**Known risk, still open:** the live API (table below) assigns the capture's zone codes to *other* counties. For example, `ILZ059` is Macoupin, `ILZ064` is Bond, `ILZ065` is Fayette, and `MOZ066` is Vernon (SGF office). Against live data, rule 3 can therefore **wrongly flag** a roster zone when a neighbouring county has an alert: a Macoupin advisory would mark Madison zones. Missed alerts are less likely, because live zone-coded alerts still carry the right `SAME` (rule 2). In one live test on 2026-12-10, a `zone=` query on a county code (`IDC009`) also returned an alert coded only with that county's forecast zone (`IDZ004`), so querying with county codes should still *fetch* them. That's one sample, not a guarantee. **Question for Joe:** Should the lookup move to the live-API codes once the puller runs against live data instead of the capture?

Every roster centroid was checked live on 2026-12-10 with `/zones?point=lat,lon&type=forecast,county` (all zones effective 2026-04-16, office LSX):

| County | FIPS / SAME | County UGC (all agree) | **API forecast zone** | Roster zone | Capture zone |
|---|---|---|---|---|---|
| **Madison, IL** | 17119 / 017119 | ILC119 | **ILZ100** | ILZ099 ✗ (Jersey) | ILZ059 ✗ (Macoupin) |
| **St. Clair, IL** | 17163 / 017163 | ILC163 | **ILZ101** | ILZ100 ✗ (Madison) | ILZ064 ✗ (Bond) |
| **Monroe, IL** | 17133 / 017133 | ILC133 | **ILZ102** | ILZ101 ✗ (St. Clair) | ILZ065 ✗ (Fayette) |
| St. Louis City, MO | 29510 / 029510 | MOC510 | **MOZ064** | MOZ065 ✗ (Jefferson) | MOZ065 ✗ |
| St. Louis Co., MO | 29189 / 029189 | MOC189 | **MOZ063** | MOZ064 ✗ (St. Louis City) | MOZ064 ✗ |
| St. Charles, MO | 29183 / 029183 | MOC183 | **MOZ061** | MOZ063 ✗ (St. Louis Co.) | MOZ063 ✗ |
| Jefferson, MO | 29099 / 029099 | MOC099 | **MOZ065** | MOZ066 ✗ (Vernon, SGF office) | MOZ066 ✗ |
| Franklin, MO | 29071 / 029071 | MOC071 | **MOZ062** | MOZ061 ✗ (St. Charles) | MOZ061 ✗ |
| Lincoln, MO | 29113 / 029113 | MOC113 | **MOZ052** | MOZ041 ✗ (Boone) | (none) |
| Warren, MO | 29219 / 029219 | MOC219 | **MOZ060** | MOZ062 ✗ (Franklin) | (none) |

The name in parentheses is the county that the wrong code actually belongs to, per the API.

- **County UGC and SAME codes agree everywhere.** In the roster, capture and API, SAME = `0` + `county_fips`.
- **All 10 roster forecast-zone codes are wrong**, and each points to a real zone for a *different* county. The IL codes are off by one (Madison has Jersey's code, and so on). If the puller filtered on the roster's `Z` codes, it would **miss Monroe's zone alerts completely** (ILZ102 isn't in the roster) and send other counties' alerts to the wrong delivery zones.
- **The capture's IL zone codes (ILZ059/064/065) match neither the roster nor the API.** Its SAME codes (017119/017163/017133) say Madison/St. Clair/Monroe, but the API says those UGCs are Macoupin/Bond/Fayette. Its MO zone codes match the roster, not the API. The capture's `SAME` codes are consistent. Per Joe's decision above, the capture's `Z` codes are still what the lookup uses.
- **Another capture issue:** the Tornado Warning *Update* on page 1 has `areaDesc: "St. Clair, IL; Monroe, IL"`, but its `UGC`/`SAME` list only St. Clair (ILC163/017163). A UGC-only match would leave out Monroe (Waterloo).

**Querying:** send both county `C` codes and the lookup's `Z` codes in `zone=`. Consider a startup check that resolves each roster centroid through `/zones?point=` and warns about mismatches, because zone numbers can change (all current definitions date from 2026-04-16).

## 5. Fields we use

Per alert, `features[i]`:

| Field | Notes |
|---|---|
| `properties.geocode.UGC` | List of county (`..C###`) or zone (`..Z###`) codes. Matched against the county UGC and the lookup's forecast-zone code. `geocode.SAME` (6 digits) is matched too (see §4). |
| `properties.messageType` | `Alert` / `Update` / `Cancel`. The payload uses capitalized values, but the `message_type` query filter takes lowercase. An Update or Cancel points to earlier messages through `properties.references`. |
| `properties.event` | e.g. `Tornado Warning`, `Wind Advisory` |
| `properties.severity` | `Extreme` / `Severe` / `Moderate` / `Minor` / `Unknown` |
| `properties.onset` | Spec: *"expected time of the beginning of the subject event"*. **Nullable.** |
| `properties.expires` | Spec: *"expiry time of the **information** of the alert message"*. Always present. |
| `properties.ends` | Spec: *"expected end time of the subject **event**"*. **Nullable.** |
| VTEC end | `properties.parameters.VTEC[0]`, e.g. `/O.NEW.KLSX.TO.A.0512.261130T2129Z-261201T0300Z/`. The end is the timestamp after `-`, in `yyMMddTHHmmZ` format (UTC). `parameters` values are **arrays**. `VTEC` can be missing, as on the Special Weather Statement in the capture. |
| `geometry` | **Can be `null`.** Never depend on it. In the capture, all warnings have polygons, but the Tornado Watch, Wind Advisories and Special Weather Statement have `geometry: null`. |

VTEC edge cases: a timestamp of `000000T0000Z` means "not specified". The capture's Tornado Warning **Update** has begin `000000T0000Z` (already in effect). An end of all zeros means **no VTEC end**, so fall through to the next rule in §6.

## 6. Time rules

1. **Convert every time to UTC** right after parsing. The payload uses local offsets (`2026-11-30T15:38:00-06:00`), while VTEC is already UTC (`...Z`). Compare and store UTC only.
2. **`expires` means the message lapses, not the hazard.** Never read `expires` as "hazard over".
3. **Hazard end:** use `ends`. If `ends` is null, use the **VTEC end**. If neither exists, treat `expires` as a **"re-check by"** time: the hazard is still assumed active until a newer pull says otherwise.

Example from the capture: the NWS St. Louis **Wind Advisory** has `expires 2026-11-30T23:00-06:00` (05:00Z), `ends: null`, and VTEC end `261201T1200Z`. The hazard runs **7 hours past `expires`**. Treating `expires` as the end would clear it too early. The Tornado Watch (`ends: null`) uses its VTEC end, `03:00Z`. The Special Weather Statement has no `ends` and no VTEC, so its `expires` becomes a re-check-by time.

## 7. Retry rule

Per HTTP request, applied **to each page separately**:

| Response | Action |
|---|---|
| `429`, `500`, `502`, `503`, `504`, timeout, connection error | **Retry** |
| `400`, `403`, `404` | **Fail fast**, no retry. `400` usually means a bad parameter, such as a malformed zone code or `area` combined with `zone` (see §1). |

- **Max 4 attempts** per request (1 try + 3 retries).
- **Backoff 2s, 4s, 8s with jitter** before retries 1, 2 and 3.
- **Honour `Retry-After`** when present, capped at **60s**: a longer value waits 60s.
- **If any page still fails after 4 attempts, the whole pull fails.** Never use a partial set of pages, because the missing alerts could be the ones that matter.

**When a pull fails:**

1. Keep the **last good pull**. Don't overwrite it.
2. Mark **every zone `STALE`** along with the time of its last successful fetch.
3. **Log** the failure (URL, status or exception, attempt count).
4. **Never output `GO`** for any zone while it is stale.

Doc notes on this rule: the docs say rate-limited requests *"may be retried after the limit clears (typically within 5 seconds)"*, which fits our backoff. The docs **don't name the status code** for rate limiting. If NWS ever rate-limits with `403`, our fail-fast rule won't retry it, so watch the logs for that.

## Doc findings to remember

- `zone` **cannot be combined** with `area` (or `point`/`region`/`region_type`). Tested: 400 error.
- **One malformed zone code causes a 400** error for the whole request. Validate codes against the spec regex first.
- **Poll no more often than every 30 seconds** (alerts FAQ).

## Other notes from the docs

- `/alerts` (not `/active`) covers only the **past 7 days**. For an archive, use NCEI.
- Tornado Watch alerts come from the local office's WCN product, **not** SPC's SEL text.
- *"NWS CAP must not be used to activate the Emergency Alert System (EAS)."*
- Contacts: operational issues go to `nco.ops@noaa.gov`; CAP and rate-limit questions go to `sdb.support@noaa.gov`.
