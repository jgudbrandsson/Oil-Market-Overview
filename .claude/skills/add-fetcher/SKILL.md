---
name: add-fetcher
description: Add a new data source fetcher to oil-dash (e.g. CFTC COT, Baker Hughes, Yahoo curve, JODI). Use when an issue asks to fetch a new source into SQLite.
---

# Add a fetcher

Reference implementations: `oildash/fetchers/eia.py` (one request per series) and `oildash/fetchers/cftc.py` (one request returns every series as columns). Copy the closer one; don't invent a new shape.

## Steps

1. **Series.** Add each series the panel needs to `config.toml` (`key`, `source`, `source_id`, `unit`, `frequency` D/W/M). Nothing the panels don't use.
   Curve data is the exception: it goes to `curve_snapshots`, not `observations`, and has no `series` rows.
2. **Fetcher module** `oildash/fetchers/<source>.py` with:
   - `SOURCE = "<source>"`
   - a pure `parse(payload_or_bytes, ...) -> rows` that raises a clear error when the format changes (missing column, sheet, key). Never return an empty list silently on a format change.
   - `run(conn, series, ..., get=<injectable http function>)` that:
     calls `db.start_run`, fetches each series in its own `try` (one bad series must not stop the others),
     writes all rows in **one** `db.transaction`, then `db.finish_run` with the joined per-series errors.
   - A trailing window on every run (so missed runs self-heal), plus a way to backfill (`--start`).
   - Error messages must never contain API keys or full request URLs with keys.
3. **CLI.** Add the source to the `fetch` choices in `oildash/__main__.py` and dispatch to its `run`. Keys come from the environment only.
4. **Fixtures.** Save a real response in `tests/fixtures/` (strip any echoed key). If the source is unreachable from the build container, hand-write it to the documented format and say so in `tests/fixtures/README.md` and the PR.
5. **Tests** `tests/test_<source>.py`, mirroring `tests/test_eia.py`: parse happy path, nulls/gaps, format change raises, one failing series doesn't block others, rerun is idempotent, failed write leaves no partial data, no secret in `fetch_log`.
6. **systemd.** Add `systemd/oil-fetch-<source>.service` + `.timer` copied from the EIA pair. Timer: schedule from `DESIGN.md` §8, `Persistent=true`, timezone `America/New_York`.
7. **Docs.** Update `DESIGN.md` §2 (series table) and §8 (schedule) if they changed; add the timer to the README install block.

## Before picking a source

- Check whether an official source already republishes the data; a new series on an existing fetcher beats a new scraper. But **check the republished series is still updated** before building on it: EIA's rig count republication had stopped in Feb 2026, which #4 only found on the Pi and then had to replace with Baker Hughes. EIA's NYMEX futures (`RCLC1`–`RCLC4`) had stopped on 5 Apr 2024, found only when #5's curve panel compared against it. Query `max(obs_date)` / `max(snapshot_date)` per source on the Pi before relying on one. A one-off look at the latest date costs nothing.
- When the source is unreachable from the build container, inspect it on the Pi first (a read-only stdlib script the owner pastes) before writing the parser.
- Monthly series are often published 1–2 months late. The trailing window must still reach them: `eia.window_start` keeps 12 months for `M`, and `web.MAX_AGE_DAYS["M"]` allows about 90 days. Add a test with a realistic lag.

## One request, many series (`cftc.py`)

- Fetch once per run; if that fails, `finish_run` with `fetch failed: …` (names no series, so every panel on the source shows it) and return `{"all": error}`.
- Parse each series from the shared rows in its own `try`. `source_id` is the column name, so a renamed column fails only that series.
- Socrata APIs (CFTC): filter with `$where` on the contract and the window, `$order` by date, page with `$limit`/`$offset`. Values arrive as strings; dates as `YYYY-MM-DDT00:00:00.000`.

## Sites without an API (`bakerhughes.py`)

- Find the download by link text, not URL: static-file links change every release.
- If the site refuses Python (403 even with browser headers) but serves `curl`, call `curl` through `subprocess` with browser headers. No new Python dependency; `curl` ships with Raspberry Pi OS.
- XLSX with the standard library: `zipfile` + `xml.etree`. Resolve the sheet through `xl/_rels/workbook.xml.rels`, find the header row by name, and stream rows with `iterparse` + `row.clear()` (the rig sheet is 40–80 MB of XML). Dates are Excel serials (`1899-12-30` + days).
- Tests build small workbooks with the same structure in code (binary fixtures of 8 MB don't belong in git); save the HTML link list as a fixture.

## Curve fetchers (`eia_curve.py`, `yahoo.py`)

- Write with `db.upsert_curve` (rows `(snapshot_date, root, contract_month, settle, source)`). It never lets a `yahoo` row overwrite an `eia` row, and never deletes. Never add a cleanup or migration touching `curve_snapshots`: it can't be re-downloaded.
- Map trade date + position to delivery month with `oildash/contracts.py`. A new root (BZ, RB, HO) needs its own expiry rule there, with tests against a few known expiry dates.
- Trade dates are New York dates (`ZoneInfo("America/New_York")`), never the Pi's local date.
- Keep only bars dated on or before both today and the contract's last trading day.
- Yahoo: one request per contract, a pause between them, a browser-like User-Agent. Check `meta.symbol` matches the request.

## Check before pushing

```sh
python3 -m pytest -q && ruff check .
OIL_DASH_DB=/tmp/t.db python3 -m oildash fetch <source>   # expect a clean failure message if offline
```
