---
name: add-panel
description: Add or change a panel on the oil-dash board (curve, positioning, supply, signal strip, 5-year bands). Use when an issue asks for something new on the dashboard page.
---

# Add a panel

The board is one page (`dashboard/index.html`) fed by one JSON route (`/api/board` in `oildash/web.py`). Visual reference with sample data: `docs/mockup.html` — reuse its markup and CSS classes for the panel you're building.

## Steps

1. **Data exists?** The series must already be fetched (see the `add-fetcher` skill). Don't add a fetcher inside a panel PR.
2. **Signals.** A new strip signal is a row in `v_signals` (thresholds in its `t` row, nowhere else), an entry in `SIGNAL_PANELS` in `web.py` and in `SIG` in the page. Read only the latest rows: going through a grouped view like `v_stocks_vs_5y` for one week computed 40 years of bands (0.5 s); the crude signal recomputes the band for its one week, with a test that both agree.
3. **Derived numbers go in a view** in `db/views.sql` (`DROP VIEW IF EXISTS` + `CREATE VIEW`). No maths in Python or JS beyond unit conversion and week-over-week changes.
4. **Freshness.** Add the panel and its series keys to `PANELS` in `oildash/web.py`. That gives it a badge and scoped error notes for free.
   - Data outside `observations` (the curve reads `curve_snapshots`) needs its own function returning the same shape (`status`, `through`, `stale_series`, `errors`); see `curve_freshness`. Decide which source failures stale the panel and which only add a note, and check the fallback source is actually still updated (the curve's EIA fallback had ended in 2024).
   - "N ago" comparisons: match within a window around the target date and say when the line becomes available; never fall back to whatever older row exists (the curve panel showed April 2024 as "1 month ago").
   - Views that join history on every page load: bound the join by `obs_date` so SQLite range-scans the primary key, and time it on 40+ years of seeded rows (`v_stocks_vs_5y` went from 400 ms to 60 ms). The Pi is 5–10× slower than the build container.
5. **JSON.** Extend `board()` with the panel's data: lists of `[date, value, ...]` rows, oldest first, limited to the window the chart shows. Convert units here (e.g. kbbl → mb) and say so in a comment.
6. **Page.** In `dashboard/index.html`:
   - copy the panel's section from `docs/mockup.html` (header with `id="b-<panel>"` badge and `id="n-<panel>"` note);
   - render it in `render(b)` with `tiles(...)` and `chart(...)`; handle "no data yet" with `empty(...)`;
   - monthly series: `markers: true` while there are under about 40 points, and say "monthly" in the chart's subtitle;
   - gaps are `null`, never 0: `chart()` breaks lines and bands at nulls and leaves them out of the tooltip (a curve shorter than M12, a week with no band yet);
   - a 5-year band: `band: { lo, avg, hi }` plus the band/average legend from the inventory panel; say in a note when a band is thin or includes an odd year (2020);
   - colors only from tokens (`--s1..--s3` for series, never status colors for series); one y-axis per chart; legend when 2+ series.
   - an explainer: make the heading a `<button class="xp" popovertarget="x-<panel>">` and add an `.xp-card` popover next to the others (after the board, before the footer; not inside `#board`, which is hidden until the data loads). Write 2 short paragraphs on the concept and how to read this panel, then exactly 3 links: Wikipedia first, then 2 primary sources (EIA, CME, CFTC, the data's publisher) over blogs. Open each link before committing; the test can't. Add the panel's heading id to `PANELS` in `tests/test_explainers.py`.
7. **Tests** in `tests/test_web.py`: the JSON shape, unit conversion, stale when a series is missing. Add a test that a failed run of the panel's source stales only that panel (`test_cftc_failure_only_stales_positioning`).
8. **Look at it.** Seed a scratch DB with a year of made-up rows, run `OIL_DASH_DB=<scratch> python3 -m oildash serve`, screenshot desktop and 400px wide with Playwright (Chromium at `/opt/pw-browsers`). Check: no horizontal overflow at 400px, labels don't collide, no console errors. Don't commit the scratch DB. After changing `db/views.sql`, run `python3 -m oildash init-db` on the scratch DB first: views are only created by `init-db`, and the page otherwise shows "no such table: v_…" (the Pi's deploy runs `init-db` before restarting, so it's fine there).
9. **Docs.** If the panel adds a view or changes the layout, update `DESIGN.md` §5–6.

## Check before pushing

```sh
python3 -m pytest -q && ruff check .
```
