# flightwatch

Local flight-price monitor: flexible-date & cabin-class fare tracking
(Google Flights data, JSON-first, with a headless-Chromium fallback reserved
for decision D1). Runs locally against a local SQLite store; this MVP is
published to the gitricko/flight-watch repo as a pull request for the captain
to review.

## Watch #1 - the captain's initial requirement (verbatim)

Captured on the design board, 2026-11-28. This is the requirement the tool
was built to serve first; it is re-stated here so it can be iterated and
travels with the repo.

> **Route:** FRA → SFO, one-way. The stay is handled by return flexibility,
> not a return ticket.
>
> **Objective:** cheapest fare found.
>
> **Dates:** flexible start date - date-flexible, price-first mode. The scan
> horizon is indefinite: the watch keeps scanning on the poll cadence until
> the captain says stop. Candidate departure dates are a rolling look-ahead
> window of about 3 months forward (stretched toward 6 when cheap).
>
> **Minimum stay:** 1 week. The watch picks the **cheapest day-pair**
> (departure day + return day) with a default minimum stay of 7 days: return
> flexibility is 7-14 days after departure, and the cheapest day-pair wins.
> A stay longer than 7 days is accepted whenever it prices cheaper; nothing
> below 7 days is ever selected.
>
> **Stops:** no more than 1; non-stop ideal - a 1-stop fare is acceptable and
> a non-stop is preferred in ranking.
>
> **Currency:** follows the origin airport. This FRA watch is EUR. A watch
> departing Singapore would be SGD.
>
> **Poll cadence:** every 6 hours.
>
> **Alerts:** notify when the captured price is a new all-time low for the
> watch, or drops at least a configurable percent below the recent low.
> Delivery is two channels: (a) a durable reminder record that reaches the
> captain through firstmate chat and repeats until the captain clears it
> (the same mechanism the property-tax / ICA personal reminders use), and
> (b) a persistent human-readable alert log / current-summary file the
> monitor lane writes and keeps current, so the captain can read the
> monitor's own output directly. No third channel.
>
> **Repo:** first published to the gitricko/flight-watch repo for the captain's
> review.
>
> **Scope:** MVP - one watch, end-to-end. A 2nd watch with more requirements
> (an explicit date range, cabin class, a specific airline, availability-first
> mode) will be added later - the watch model is forward-compatible with it,
> but only watch #1 ships now.

The machine form of this requirement is `watches/fra-sfo.yaml`.

## Layout

```
flightwatch/            the package
  watch.py              watch model + config parsing (YAML subset / JSON)
  prices.py             PricePoint - the one value every layer passes around
  fetch.py              fetch(watch) -> PricePoint[]  +  canary_fetch
  obscura.py            Obscura browser transport (CDP) - the default browser
  fareguard.py          the fare guard: refuse placeholder fares, quarantine them
  return_leg.py         the return-leg browser flow (Obscura default)
  store.py              append-only SQLite price history + quarantine table
  alerts.py             alert engine + the two delivery channels
  cli.py                poll / canary / smoke / summary / alerts / clear / check
  poll-loop.sh          the shipped 6h poll loop
  __main__.py           python3 -m flightwatch ...
tools/install-obscura.sh  downloads + verifies the pinned Obscura release
tools/deps-check.sh      read-only Obscura update probe (JSON, exit 1 if newer)
watches/fra-sfo.yaml    watch #1
tests/                  offline unit tests (stubbed fetch, recorded payloads)
data/prices.db          SQLite store (gitignored, created on first poll)
state/flightwatch-summary.md   the monitor's persistent human-readable summary
```

## Config reference

A watch is a YAML file (or JSON) under `watches/`. The schema is closed:
unknown keys are rejected rather than ignored, so a typo in a future watch
reads as an error, never as a silent default. `schema_version: 1`.

| key | required | default | meaning |
| --- | --- | --- | --- |
| `watch_id` | yes | - | slug used in the store and the captain-hold task id |
| `origin`, `destination` | yes | - | 3-letter airport codes |
| `mode` | no | `price_first` | `price_first` (flexible dates, cheapest fare) or `availability_first` (fixed dates + class; the later 2nd-watch mode) |
| `trip` | no | `oneway` | `oneway` or `roundtrip` |
| `cabins` | no | `[economy]` | list: `economy`, `premium_economy`, `business`, `first`, `any` |
| `date_window.days` | no | `90` | rolling look-ahead, anchored to "today" each poll (the indefinite horizon is the sliding window) |
| `date_window.max_days` | no | unset | optional stretch toward 6 months; must be `>= days` and `<= 366` |
| `stop_policy.max_stops` | no | `1` | hard ceiling: `0`, `1`, or `2` |
| `stop_policy.prefer_nonstop` | no | `true` | rank non-stop ahead of a cheaper 1-stop |
| `min_stay_days` | no | `0` | floor on the day-pair stay; nothing below it is ever selected |
| `return_flexibility_days` | no | `[0, 0]` | `[min, max]` days after departure the return may land; the cheapest day-pair in that band wins |
| `currency` | no | from origin | per-watch, defaulting to the origin airport's local currency |
| `alert.rule` | no | `new_all_time_low` | or `drop_below_recent_low` |
| `alert.recent_drop_percent` | no | `10` | trigger threshold for the recent-low rule |
| `alert.recent_window_days` | no | `14` | look-back for "recent low" |
| `alert.repeat_until_cleared` | no | `true` | the captain's "keep reminding until I clear it" |
| `delivery.captain_hold` | no | `true` | durable firstmate reminder, repeating until cleared |
| `delivery.captain_hold_task` | no | `flightwatch-alert-<watch_id>` | the backlog task id the reminder is held under |
| `delivery.summary_file` | no | unset | persistent monitor summary the captain reads directly; relative paths resolve against the repo root |
| `source` | no | `google_flights` | the fare source name |
| `transport` | no | `http_json` | `http_json`, `chromium`, or `obscura` (the default browser transport when its CDP endpoint is reachable; see "Browser transports") |
| `interval_hours` | no | `6` | the poll cadence |
| `airlines` | no | `[]` | forward-compatible: preferred carriers (later availability watch) |
| `depart_after`, `depart_before`, `return_after`, `return_before` | no | `""` | forward-compatible: explicit date bounds (later watch) |
| `passengers` | no | `1` | 1-9 |
| `notes` | no | `""` | free text, travels with the watch |

### How to add a watch

1. Copy `watches/fra-sfo.yaml`, rename the file and `watch_id`, and change the
   fields you need - for example a later availability watch:
   `mode: availability_first`, `cabins: [business]`, `airlines: [SQ]`,
   `depart_after`/`depart_before` bounds. No code change is required; the model
   already carries those fields.
2. `python3 -m flightwatch.cli check --watch watches/` - it validates every
   watch file against the schema.
3. Point the poller at it: `python3 -m flightwatch.cli poll --watch
   watches/<new>.yaml`, or add a loop/cron line (below).

## The fetch layer (what was shipped)

Primary source: Google Flights data over plain HTTP. The public web app is
behind a consent wall, so the transport sends the browser-style `q=` search
URL to `https://www.google.com/travel/flights` with the `SOCS=CAI` consent
cookie and a browser User-Agent, and parses the `AF_initDataCallback` payload
the page embeds (`ds:1`). Read-only, no account, no auth.

**Shipped strategy: per-day queries (the documented fallback).** Verified on
the live endpoint: a single query - including the date-range and month forms -
returns itineraries for **one** departure day, and the unofficial HTTP payload
has no multi-day fare grid (the `/travel/explore` endpoint returns no fare
grid over plain HTTP either). So `fetch(watch)` loops the rolling window, one
request per departure day, and aggregates each day's cheapest fare per
(cabin, stop_count). A day with no matching departures (e.g. "today") comes
back as Google's compact per-day price grid - that is a *healthy* answer,
recorded as an empty day, not an error.

Because the endpoint is unofficial, a request sometimes answers HTTP 200 with
no expected payload rather than erroring. Each day is retried a few times with
a short exponential backoff (`MAX_DAY_ATTEMPTS`, `RETRY_BACKOFF_SECONDS`)
before it counts as a fetch error; a *full* window of 90 days completes in
roughly 2-3 minutes, far inside the 6-hour cadence.

The interface is `fetch(watch) -> list[PricePoint]` plus
`register_transport(name, fn)`, so browser transports register without
touching any caller. Every live probe goes through one transport with an
explicit timeout - no unbounded network calls.

## Browser transports: Obscura default, plain Chromium fallback

Google answers some datacenter IPs with a consent interstitial (a redirect to
consent.google.com) and bot-check pages instead of the search results -
verified live on 2026-12-12 against the FRA→SFO New Year search: plain
headless Chromium was walled, while [Obscura](https://github.com/h4ckf0r0day/obscura)
(Apache-2.0), a headless stealth browser exposing a standard CDP endpoint,
rendered the real page after a consent click (11 results, cheapest from
EUR 3,150, no captcha). Obscura is therefore the **default browser transport**
for the recrawl fetch and the return-leg flow; `flightwatch/obscura.py`
drives it with Playwright's `connect_over_cdp` and handles the consent
interstitial explicitly - a persistent interstitial or a bot-check page is a
flow failure (a `FetchError`/`ReturnFlowError`), never empty results.

### Installing Obscura (pinned to v0.2.9)

The binary is never committed. `tools/install-obscura.sh` downloads the
pinned release for the host arch (`aarch64-linux-stealth` or
`x86_64-linux-stealth`) into `.tools/obscura/` (gitignored), verifies the
download's SHA-256 against the hash pinned in the script (the pins match
the release's official SHA256SUMS file), verifies it runs
(`obscura --version`), and can start the CDP server:

```sh
tools/install-obscura.sh install          # download + verify (v0.2.9)
tools/install-obscura.sh serve            # obscura serve --stealth --port 9333
```

`OBSCURA_VERSION`, `OBSCURA_HOME`, and `OBSCURA_PORT` override the defaults.
Bumping `OBSCURA_VERSION` **requires** updating the pinned SHA-256 hashes in
`tools/install-obscura.sh` (`EXPECTED_SHA256`); the installer refuses to
install a download whose hash does not match, so an unpinned variant or a
tampered download fails loudly. To learn when a newer release exists without
installing anything, run `tools/deps-check.sh` - a read-only JSON report that
exits 1 when an update is available:

```sh
tools/deps-check.sh            # {"pinned": "0.2.9", "latest": "v0.2.9", ...}; exit 1 if newer
tools/deps-check.sh --offline  # skip the network; "latest": null
```
Playwright (`pip install playwright`) is the client; no browser download is
needed for the Obscura path.

### Running through a residential proxy

Google throttles datacenter IPs to bot-check pages often; a residential
endpoint (a home-ISP SOCKS5 proxy) clears the front door. Obscura takes the
endpoint on its command line - flightwatch never sees or stores the
credential, so nothing proxy-related is ever committed:

```sh
# Start the CDP server through the residential endpoint (credentials stay
# in the environment of this command, not in any repo file):
OBSCURA_PROXY="socks5://USER:PASS@HOST:PORT" tools/install-obscura.sh serve
# ...or equivalently, straight through Obscura:
.tools/obscura/obscura serve --stealth --port 9333 --proxy "socks5://USER:PASS@HOST:PORT"

# Then point flightwatch at it:
FLIGHTWATCH_OBSCURA_CDP_URL=http://127.0.0.1:9333 \
  python3 -m flightwatch recrawl --spec spec.json --flow-timeout 240
```

`OBSCURA_PROXY` is passed to `obscura serve` as `--proxy` by
`tools/install-obscura.sh serve`; it is read from the environment only and is
never written into the repo, the spec file, or any report. Behind a
residential proxy every page step is slower, so give the return-leg flow a
generous `--flow-timeout` (the default is 240s per origin); the flow now
retries through transient bot-check pages instead of failing the origin.

### Selection and fallback

- Default: `obscura` when its CDP endpoint answers a `/json/version` probe
  (`FLIGHTWATCH_OBSCURA_CDP_URL`, default `http://127.0.0.1:9333`).
- Fallback: when the endpoint is unreachable the flow logs clearly and falls
  back to plain headless Chromium (the return-leg flow) or the HTTP JSON path
  (the day fetch) - never a crash.
- Force either path with `FLIGHTWATCH_TRANSPORT=http_json|chromium|obscura`
  (watch config `transport:` and the recrawl `--transport` flag), or
  `FLIGHTWATCH_FLOW_TRANSPORT` / `recrawl --flow-transport` for the
  return-leg flow alone.

The verify-or-reject contract is unchanged by any transport: verified returns
are presented, unverifiable returns are filtered out with a concrete reason,
and no flight number, carrier, or layover is ever synthesized.

## Store

Local SQLite at `data/prices.db` (gitignored), append-only, keyed by
`(watch_id, departure_date, stop_count, cabin, price_cents, captured_at)`.
Prices are held in cents in the watch's currency (Google reports whole
currency units; the fetch layer converts on the way in). Nothing is ever
rewritten: "cheapest ever" and "% below recent low" are plain queries over
the history. Stdlib `sqlite3` only - no new runtime dependency.

Schema v2 adds the `quarantined_fares` table (the fare guard's audit trail,
see below); a v1 store is migrated in place by `CREATE TABLE IF NOT EXISTS`.

## Fare guard

Google Flights does not carry real inventory for every far-future day it
quotes. The observed failure (FRA→SFO, January 2027): 15 consecutive days
(2027-01-14, -15, and -19 through -31) all carrying the SAME flat price to
the cent (EUR 360.00, TAP Air Portugal, one stop, the Lisbon connection
padded to about 14 hours), while the surrounding days on the very same routing
quote EUR 433-600 with a normal 85-115 minute Lisbon connection. The
fetch layer stored it verbatim, and the placeholder became a `NEW ALL-TIME
LOW` alert - the captain was paged with a price that cannot be booked.

`flightwatch/fareguard.py` therefore sits **between fetch and store**: a
candidate fare that carries the placeholder signature is refused before it is
ever stored, so it can never become an all-time low or page the captain.
Nothing vanishes silently - every refusal lands in the store's
`quarantined_fares` table with the rule and the reason, the poll prints a
`fare guard:` line, and the summary headlines what was held back.

### The two rules

**Rule 1 - far-out flat price run (the only reliable signature).** A
byte-identical price - one carrier at one stop count - quoted on at least
`min_flat_run_days` DISTINCT departure days, each at least `far_future_days`
after **its own capture date**, is the flat-far-future block Google prints
for days it has not loaded inventory for. This is what catches the 15-day
EUR 360 TAP block.

**Rule 2 - corroboration required.** The flat run alone is NOT enough to
refuse: it must also carry an independent placeholder tell on its
itineraries - either an **impossible duration** (a row below the route's
minimum plausible duration, derived from the route's great-circle distance or
from `min_duration_minutes` when set) or **inconsistent durations** (the
block's rows disagree about duration by more than the documented spread
while the price is byte-identical). If the flat run has no such tell it is
LEFT ALONE: a real far-out itinerary can legitimately hold one price across
many days - the byte-identical EUR 1369 United non-stop block (consistent
695-min durations) is real and survives the guard.

**Rule 3 - connection and duration are corroborating detail ONLY.** Neither
connection length, duration, nor "the fare is too cheap" ever refuses a fare
on its own: a long layover is completely normal on a cheap fare - the
captain-verified EUR 493 TAP fare carries a 13h40m Lisbon connection, and
the EUR 877 / EUR 970 near-term fares both survive the guard. This is what
the previous guard attempt got wrong, and why this module has no
per-fare duration or layover rule at all.

**Sibling-price band (documented extension of Rules 1+2).** A placeholder
block does not always hold to the cent on every one of its days: the
observed EUR 360 block also quoted EUR 367 on one day, all on the SAME TAP
1-stop itinerary shape. If only the byte-identical price were excluded from
the reads, that EUR 367 sibling would survive and become the new all-time
low - exactly the defect the previous attempt shipped. So when a family
(carrier + stop count) carries the placeholder signature, every far-out
price in that family up to `max_flat_spread`% above the dominant price joins
the exclusion set. The default **20** catches the observed 367 (360 x 1.20
= 432), while the genuine EUR 1369 United non-stop block - whose prices vary
1369..1983 and which carries no duration tell - stays out of the band.

**Rule 4 - legacy rows are ignored at read time.** Rows captured before the
guard existed are never rewritten (the store is append-only). Instead the
reads the captain sees - all-time low, recent low, cheapest upcoming, and
the alert engine's baselines - are quarantine-aware: the guard's signature
test is re-applied to the stored history and the excluded prices are dropped
from the query, so the legacy EUR 360 rows stop setting the all-time low.

### The config

Optional under `fare_guard:` in a watch file; every key defaults to the
module default when absent or `0`, so existing watches keep working
untouched.

| key | default | meaning |
| --- | --- | --- |
| `min_flat_run_days` | `5` | distinct far-out days at one byte-identical price that make the placeholder run (sits above the longest genuine far-out run observed; far below the 15-day placeholder run) |
| `far_future_days` | `30` | days after a row's own capture date before a flat run counts as the far-future signature (the captain-verified real fares were quoted 1-15 days out; the placeholder block starts at 45) |
| `max_flat_spread` | `20` | sibling-price band: up to this percent above the dominant price joins the exclusion set when the family is a placeholder (360 -> 432 catches the observed 367 sibling) |
| `min_duration_minutes` | `0` | explicit duration floor for Rule 2's impossible-duration tell; `0` derives it from the route's great-circle distance |

Tuning is per watch, so a later Singapore watch with genuinely long
connections keeps its own numbers without touching FRA→SFO. Every threshold
is validated as a non-negative integer at load time.

### The bias

An omitted fare is safe (the next poll re-checks it); a false all-time low is
the dangerous outcome (it pages the captain with a lie). The corroboration
requirement and the run-length threshold are what keep that bias from
swallowing a real fare; `min_flat_run_days` and `far_future_days` are tuned
to sit between the confirmed-real evidence (EUR 493/523/877/970 near-term,
EUR 1369/1648 far-out United blocks) and the confirmed placeholder (the
15-day EUR 360 TAP block).

## Alerts and delivery

The alert engine (per watch #1): notify when the captured price is a
**new all-time low** for the watch, or drops at least
`recent_drop_percent` below the **recent low** over `recent_window_days`.
Re-polling an open alert does not mint duplicates - the open alert's reminder
is what repeats.

Delivery is the two channels the captain settled on, no third:

1. **Durable captain reminder (repeats until cleared).** The poll raises a
   firstmate captain-held backlog task
   (`bin/fm-captain-hold.sh hold flightwatch-alert-<watch_id>`) - the exact
   same mechanism the property-tax and ICA personal reminders use. Firstmate
   turns it into a chat reminder at every review until the captain clears
   it, at which point `bin/fm-captain-hold.sh answer ... --release` closes it
   and flightwatch records the local clear. Only the captain's word closes a
   reminder; dates passing never do.
2. **Persistent human-readable summary.** `state/flightwatch-summary.md` is
   rewritten on every poll and carries the current state: all-time low,
   recent low, cheapest upcoming table, open alerts, and the last poll runs.
   The captain can read the monitor's own output directly.

`python3 -m flightwatch.cli alerts` lists the alert history, and
`python3 -m flightwatch.cli clear` marks open alerts cleared locally and prints
the captain's own release command. Note that `fm-captain-hold.sh` refuses to
reopen a task id that has already been closed, so if the configured id is no
longer reusable the poll raises the hold under a dated sibling id
(`<task-id>-YYYYMMDD`) instead of failing - the reminder still repeats until the
captain clears whatever id is live, and `alerts` shows which one is open.

## Canary (R7 discipline)

Because the Google endpoint is unofficial, `poll` runs a one-request canary
**before** touching the window: a representative day must answer with a sane
structured payload - either priced itineraries or a well-formed per-day grid.
If no probe day does, the poll reports `canary=FAILED` and exits 3: a broken
source is LOUD, never silent. `python3 -m flightwatch.cli canary` runs the
check standalone (`--json` for machine-readable evidence).

## Scheduling (6-hour cadence)

Shipped: `flightwatch/poll-loop.sh` - polls now, then sleeps to the next
hour-multiple of the interval. Local-only, no init system needed.

Equivalent cron form (one line per watch, run as the monitor user):

```
0 */6 * * * cd /path/to/flightwatch && python3 -m flightwatch.cli poll --watch watches/fra-sfo.yaml >> data/poll.log 2>&1
```

Equivalent systemd timer:

```
# flightwatch-poll.service:  ExecStart=/usr/bin/python3 -m flightwatch.cli poll --watch watches/fra-sfo.yaml
# flightwatch-poll.timer:    OnCalendar=*-*-*00/6:00:00   Persistent=true
```

## Testing

Offline (no network): `python3 -m unittest tests.test_flightwatch -v`.
Covers the watch model (schema closure, forward-compatible fields, the sliding
window), the store (append-only invariants, schema check, all-time and recent
lows), the alert engine (both trigger rules, repeat suppression, the first-poll
baseline), the fetch layer's per-day retry on a transient bad answer, and the
Google payload parser against recorded fixtures in `tests/fixtures/` (trimmed to
the `ds:1` payload each case needs).

The recrawl command has its own offline tests in `tests/test_recrawl.py` and
`tests/test_recrawl_history.py`, which use the same recorded fixtures and
stubbed transports.

Live smoke, by hand (not part of the loop):

```
python3 -m flightwatch.cli smoke --watch watches/fra-sfo.yaml --days 3 \
  --out data/flightwatch-mvp-build/smoke-evidence.json
```

It prints one day's real fares plus the JSON evidence; first run is recorded
under `data/flightwatch-mvp-build/smoke-evidence.json` in the firstmate
data directory (outside this repo).

## Recrawl: dated price tracking for a saved trip

The `recrawl` subcommand re-runs a saved trip's probe spec and writes a dated
snapshot plus a running price history. It is designed for the captain's use
case: track whether live flight prices drop or climb as departure approaches.

### Quick start

1. Create a JSON spec file (example at `tests/fixtures/recrawl-spec-example.json`):

```json
{
  "origins": ["FRA", "MUC"],
  "destination": "SFO",
  "departure_date": "2026-12-15",
  "return_date": "2026-12-22",
  "cabin": "business",
  "currency": "EUR",
  "max_stops": 1,
  "max_layover_min": 180,
  "passengers": 3,
  "out_dir": "/path/to/output/dir"
}
```

2. Run the recrawl:

```bash
python3 -m flightwatch.cli recrawl --spec /path/to/spec.json
```

This writes two files to `out_dir`:
- `report-YYYY-MM-DD.md` — the dated snapshot with a ranked table of all
  itineraries matching the filters, plus direct-vs-1-stop callouts, the
  return-verification warning, and the filtered-out itineraries with their
  reasons (see "How it works" below).
- `price-history.md` — regenerated on every run from ALL dated reports present
  (including an undated `report.md` as day 0). Shows per-itinerary price on
  each dated day, day-over-day delta, cumulative delta vs day 0, and a verdict
  (falling / flat / rising / volatile).

3. Re-run on subsequent days to build the price history. Each run adds a new
   `report-YYYY-MM-DD.md` and updates `price-history.md`.

### Spec reference

| key | required | meaning |
| --- | --- | --- |
| `origins` | yes | list of 3-letter origin airport codes |
| `destination` | yes | 3-letter destination airport code |
| `departure_date` | yes | YYYY-MM-DD, fixed departure date |
| `return_date` | yes | YYYY-MM-DD, fixed return date |
| `cabin` | yes | economy, premium_economy, business, first |
| `currency` | yes | 3-letter ISO currency code |
| `max_stops` | yes | 0, 1, or 2 |
| `max_layover_min` | yes | maximum layover in minutes |
| `passengers` | yes | 1-9 |
| `out_dir` | yes | directory for report and history files |

### How it works

- The fixed-date URL building reuses the project's own URL builder by driving it
  through a `Watch` whose window resolves to the spec's fixed dates (the
  `min_stay_days` trick: a 1-day window with `min_stay_days` set to the exact
  stay length).
- One fetch per origin, with a polite sleep between origins.
- Fare guard runs on every origin's results (placeholder fares are quarantined,
  not stored).
- Return-leg verification: a round-trip price is only presented as bookable
  when its return leg parses and matches the spec (return date, stop count,
  layover cap). The layover rule applies to both legs. A price whose return
  leg cannot be verified is filtered out with a recorded reason and counted
  in a report-level warning - never estimated. Note: Google Flights' round-trip
  initial query returns outbound-selection itineraries only; the return-leg
  selection lives behind a second page step the HTTP transport does not
  perform. That step is completed by the browser flow in
  `flightwatch/return_leg.py` - Obscura (CDP) by default, plain headless
  Chromium as the documented fallback (see "Browser transports") - whose
  captured `FlightsFrontendService` response supplies the real return legs.
  Behind a residential proxy every step is slower and Google throttles often,
  so the flow waits with a proxy-sized budget and retries through transient
  bot-check pages (back off briefly, reload, re-select) instead of failing the
  origin; a throttle that survives the whole `--flow-timeout` budget is
  reported as a throttle, never as empty results. A price still without a
  verifiable return after the flow is rejected as an unverifiable return.
- The ranked table shows both legs: outbound routing + layover + flight
  numbers, and return routing + layover + flight numbers.
- Stable itinerary key for joining across days: (origin, stop-city-or-DIRECT,
  marketing flight numbers), where the flight-number string covers outbound
  and return legs alike ("TP 123/TP 456 out, UA 880 return"), so the key
  stays stable across days for the same itinerary.
- The history file is derived, never hand-edited; missing days show as absent,
  not zero.

## Out of scope (MVP)

The 2nd watch (available now as config), multi-watch fan-out, and a web
dashboard (a separate later task), booking/booking-automation - the tool
monitors and alerts, it never books. (The fare guard that filters placeholder
fares ships with this PR; see "Fare guard" above.)
