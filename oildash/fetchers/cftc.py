"""CFTC Commitments of Traders: managed-money positions in NYMEX WTI.

Disaggregated futures-only report, from the CFTC's public Socrata API (no key).
One request returns every column for the contract; each configured series is one
column, parsed on its own, so a renamed column only fails that series. Dates are
the report's "as of" Tuesday; the CFTC publishes them on Friday afternoon.
"""

import json
import re
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

from .. import db
from ..config import Series

SOURCE = "cftc"
URL = "https://publicreporting.cftc.gov/resource/72hh-3qpy.json"
CONTRACT = "067651"  # WTI-PHYSICAL, NYMEX
DATE_COLUMN = "report_date_as_yyyy_mm_dd"
PAGE_SIZE = 5000

GetJson = Callable[[str, dict[str, Any]], Any]


class CFTCError(Exception):
    pass


def http_get_json(url: str, params: dict[str, Any]) -> Any:
    req = urllib.request.Request(f"{url}?{urllib.parse.urlencode(params)}")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as e:
        body = e.read(300).decode(errors="replace")
        raise CFTCError(f"HTTP {e.code} from {url}: {body}") from None
    except urllib.error.URLError as e:
        raise CFTCError(f"cannot reach {url}: {e.reason}") from None


def fetch_records(start: str, get_json: GetJson = http_get_json) -> list[dict[str, Any]]:
    """Every report row for the contract dated on or after `start`, oldest first."""
    records: list[dict[str, Any]] = []
    offset = 0
    while True:
        page = get_json(URL, {
            "$where": f"cftc_contract_market_code='{CONTRACT}' "
                      f"AND {DATE_COLUMN} >= '{start}T00:00:00'",
            "$order": DATE_COLUMN,
            "$limit": PAGE_SIZE,
            "$offset": offset,
        })
        if not isinstance(page, list):
            raise CFTCError("response is not a list of rows; the API format may have changed")
        records.extend(page)
        offset += len(page)
        if len(page) < PAGE_SIZE:
            return records


def report_date(record: dict[str, Any]) -> str:
    raw = record.get(DATE_COLUMN)
    m = re.match(r"(\d{4}-\d{2}-\d{2})", raw) if isinstance(raw, str) else None
    if not m:
        raise CFTCError(f"row has no usable {DATE_COLUMN}: {raw!r}")
    return m.group(1)


def parse(records: list[dict[str, Any]], series: Series) -> list[tuple[str, str, float]]:
    """One series (= one column) out of the report rows."""
    if records and all(series.source_id not in r for r in records):
        raise CFTCError(f"column {series.source_id!r} missing; the report format may have changed")
    rows = []
    for r in records:
        value = r.get(series.source_id)
        if value is None or value == "":
            continue
        rows.append((series.key, report_date(r), float(value)))
    return rows


def run(
    conn: sqlite3.Connection,
    series: list[Series],
    start: str,
    get_json: GetJson = http_get_json,
) -> tuple[int, dict[str, str]]:
    """Fetch and store every series. Returns (rows upserted, {series_key: error})."""
    run_id = db.start_run(conn, SOURCE)
    rows: list[tuple[str, str, float]] = []
    failures: dict[str, str] = {}
    try:
        records = fetch_records(start, get_json)
    except Exception as e:  # noqa: BLE001 - recorded in fetch_log, then reported
        db.finish_run(conn, run_id, 0, f"fetch failed: {e}")
        return 0, {"all": str(e)}
    for s in series:
        try:
            rows.extend(parse(records, s))
        except Exception as e:  # noqa: BLE001 - one bad column must not stop the rest
            failures[s.key] = str(e)
    try:
        with db.transaction(conn):
            n = db.upsert_observations(conn, rows, db.utcnow())
    except Exception as e:
        db.finish_run(conn, run_id, 0, f"write failed: {e}")
        raise
    error = "; ".join(f"{k}: {v}" for k, v in failures.items()) or None
    db.finish_run(conn, run_id, n, error)
    return n, failures
