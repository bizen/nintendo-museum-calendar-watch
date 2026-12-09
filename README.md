# nintendo-museum-calendar-watch

Always-on **public calendar poller** for [Nintendo Museum](https://museum-tickets.nintendo.com/) first-come ticket dates.

It does **not** log in, buy tickets, store accounts, or hold a cart. It only GETs the public calendar API and, when a date in the watch window *newly* becomes open, POSTs a webhook so a separate private routine can wake a machine that places the hold.

## What it watches

- `GET https://museum-tickets.nintendo.com/api/calendar?target_year=&target_month=` for **December 2026** (window 12/22-12/29)
- Header: `X-Requested-With: XMLHttpRequest`
- Window: `2026-12-22` .. `2026-12-29`
- Open = `apply_type == 3` and `sale_status == 1` and `open_status == 1` and not `is_temporary_closure`

## How the 24/7 loop works

`.github/workflows/poll.yml` runs on GitHub-hosted `ubuntu-latest`:

- Cron every hour (`10 * * * *`) plus `workflow_dispatch`
- Each job loops for about **5 hours 45 minutes** (under the 6-hour cap), polling every **2.5 seconds** (backs off on HTTP 403/429)
- A concurrency group (`nintendo-museum-calendar-poller`, `cancel-in-progress: false`) lets the next run **queue** instead of killing the current one. Hourly cron keeps a fresh successor pending, so handoff is a few seconds, not an hour.

Deduping and the heartbeat live on the `watch-state` branch (`state.json`, `heartbeat.json`). Already-open dates are seeded on first run and are **not** notified. If a date later closes and re-opens, it is notified once again.

## Heartbeat

`heartbeat.json` on `watch-state` is updated at least every few minutes while the poller is healthy:

https://raw.githubusercontent.com/bizen/nintendo-museum-calendar-watch/watch-state/heartbeat.json

`.github/workflows/health.yml` runs every 15 minutes. If the last successful poll is older than 15 minutes and no poll job is in progress, it sends a `nintendo_museum_health` / `EXTERNAL_POLLER_STALE` webhook (not a slot-open event).

## Secrets

Repository Actions secrets (never committed):

- `WEBHOOK_URL`
- `WEBHOOK_SECRET`

## Manual test

Actions → poll → Run workflow → enable **test_webhook** (and optionally **once**). That sends:

```json
{
  "event": "nintendo_museum_health",
  "status": "EXTERNAL_POLLER_TEST",
  "test": true,
  "held_by_external": true,
  "dates": [],
  "cart": { "status": "TEST", "path": "external" }
}
```

A test payload is **not** a ticket opening. It must be ignored by the hold path.
