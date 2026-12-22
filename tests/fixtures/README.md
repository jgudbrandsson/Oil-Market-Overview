# Fixtures

These files were written by hand because the build environment can't reach
api.eia.gov or Yahoo. The `eia_*` files follow the documented EIA API v2
`seriesid` shape; the `yahoo_*` files follow the shape of Yahoo's v8 chart
endpoint (undocumented, so check them first).

Replace them with real captured responses on the Pi:

```sh
curl -s "https://api.eia.gov/v2/seriesid/PET.RWTC.D?api_key=$EIA_API_KEY&start=2026-09-28" > eia_rwtc_daily.json
```

CFTC (no key), the disaggregated futures-only report for NYMEX WTI:

```sh
curl -s "https://publicreporting.cftc.gov/resource/72hh-3qpy.json?\$where=cftc_contract_market_code='067651'%20AND%20report_date_as_yyyy_mm_dd%3E='2026-12-01T00:00:00'&\$order=report_date_as_yyyy_mm_dd" > cftc_wti_disagg.json
```

`cftc_wti_disagg.json` is hand-written too (the 8 Dec short figure is blank on
purpose, to test gaps); a captured file has many more columns, which the parser
ignores.

Baker Hughes: `bakerhughes_page.html` holds the link list seen on the Pi
(22 Dec 2026). The report itself is an 8 MB .xlsx, too big to commit, so
`tests/test_bakerhughes.py` builds small workbooks with the same structure
(sheet *NAM Weekly*, header row 11, shared strings, Excel serial dates, blank
padding rows). Re-check the layout when the fetcher breaks:
`curl -A 'Mozilla/5.0 …' -o report.xlsx <link>` and list the sheet's header row.

Before committing a captured file, remove `api_key` from its `request.params`
block if EIA echoes it back.

Yahoo (no key):

```sh
curl -s -A 'Mozilla/5.0' "https://query1.finance.yahoo.com/v8/finance/chart/CLZ26.NYM?range=5d&interval=1d" > yahoo_clz26.json
curl -s -A 'Mozilla/5.0' "https://query1.finance.yahoo.com/v8/finance/chart/CLV26.NYM?range=5d&interval=1d" > yahoo_not_found.json
```

The tests pin the fixture's dates and prices, so update their expected values
when you swap in a captured file.
