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
  store.py              append-only SQLite price history
  alerts.py             alert engine + the two delivery channels
  cli.py                poll / canary / smoke / summary / alerts / clear / check
  poll-loop.sh          the shipped 6h poll loop
  __main__.py           python3 -m flightwatch ...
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
| `transport` | no | `http_json` | `http_json` now; `chromium` slots in for D1 without caller changes |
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
`register_transport(name, fn)`, so the headless-Chromium fallback of
decision D1 registers as `transport: chromium` without touching any caller.
Every live probe goes through one transport with an explicit timeout - no
unbounded network calls.

## Store

Local SQLite at `data/prices.db` (gitignored), append-only, keyed by
`(watch_id, departure_date, stop_count, cabin, price_cents, captured_at)`.
Prices are held in cents in the watch's currency (Google reports whole
currency units; the fetch layer converts on the way in). Nothing is ever
rewritten: "cheapest ever" and "% below recent low" are plain queries over
the history. Stdlib `sqlite3` only - no new runtime dependency.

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

Live smoke, by hand (not part of the loop):

```
python3 -m flightwatch.cli smoke --watch watches/fra-sfo.yaml --days 3 \
  --out data/flightwatch-mvp-build/smoke-evidence.json
```

It prints one day's real fares plus the JSON evidence; first run is recorded
under `data/flightwatch-mvp-build/smoke-evidence.json` in the firstmate
data directory (outside this repo).

## Out of scope (MVP)

The 2nd watch (available now as config), multi-watch fan-out, a web
dashboard (a separate later task), booking/booking-automation - the tool
monitors and alerts, it never books - and the fare guard that filters fake
placeholder fares (that guard lands separately, after this PR).
