"""Baker Hughes North America rig count, weekly, from their XLSX report.

There is no API. The rig count page lists files whose links change every week,
so the file is found by its link text. The site refuses Python's HTTP client
(403, even with browser headers) but serves curl, so downloads go through the
system `curl` (present on Raspberry Pi OS). Both are the fragile parts: when
either changes, this source's run fails and only the supply panel goes stale.

The "NAM Weekly" sheet is one row per county x basin x trajectory x week, so a
series is a sum: `source_id` is "<Country>|<DrillFor>", e.g. "UNITED STATES|Oil".
The current report starts in 2024; a sister archive file with the same layout
covers 2013 to Aug 2025 and is read only when backfilling before 2024.
"""

import html as htmllib
import io
import re
import sqlite3
import subprocess
import xml.etree.ElementTree as ET
import zipfile
from collections import defaultdict
from collections.abc import Callable
from datetime import date, timedelta

from .. import db
from ..config import Series

SOURCE = "bakerhughes"
BASE = "https://rigcount.bakerhughes.com"
PAGE = BASE + "/na-rig-count"
CURRENT = re.compile(r"^North America Rig Count Report\b", re.I)
ARCHIVE = re.compile(r"^North America Rig Count New Report \(20\d\d", re.I)
ARCHIVE_UNTIL = "2024-01-01"  # the current report starts in January 2024
SHEET = "NAM Weekly"
COLUMNS = ("Country", "DrillFor", "US_PublishDate", "Rig Count Value")
CURL_HEADERS = [
    "-A", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "-H", "Accept: text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "-H", "Accept-Language: en-US,en;q=0.9",
]
M = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
EXCEL_EPOCH = date(1899, 12, 30)

Get = Callable[[str], bytes]


class BakerHughesError(Exception):
    pass


def http_get(url: str) -> bytes:
    try:
        r = subprocess.run(
            ["curl", "-sS", "-f", "-L", "--compressed", "--max-time", "180", *CURL_HEADERS, url],
            capture_output=True, timeout=200, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise BakerHughesError(f"curl failed for {url}: {e}") from None
    if r.returncode != 0:
        err = r.stderr.decode(errors="replace").strip()[:200]
        raise BakerHughesError(f"curl exit {r.returncode} for {url}: {err}")
    return r.stdout


def find_link(page: str, pattern: re.Pattern) -> str:
    """URL of the first link whose text matches `pattern`."""
    for href, text in re.findall(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', page, re.S):
        label = htmllib.unescape(re.sub(r"<[^>]+>|\s+", " ", text)).strip()
        if pattern.search(label):
            return href if href.startswith("http") else BASE + href
    raise BakerHughesError(
        f"no link matching {pattern.pattern!r} on {PAGE}; the page may have changed"
    )


def _col(ref: str) -> str:
    return re.sub(r"\d", "", ref)


def _publish_date(raw: str) -> str:
    """Excel serial (45898) or dd/mm/yyyy text -> ISO date."""
    if re.fullmatch(r"\d+(\.\d+)?", raw):
        return (EXCEL_EPOCH + timedelta(days=int(float(raw)))).isoformat()
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", raw)
    if m:
        return date(int(m[3]), int(m[2]), int(m[1])).isoformat()
    raise BakerHughesError(f"unrecognised publish date {raw!r}")


def parse_workbook(data: bytes) -> dict[tuple[str, str, str], float]:
    """Sum the weekly sheet into {(country, drill_for, publish date): rigs}.

    Streams the sheet (about 40-80 MB of XML) instead of loading it whole.
    """
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        workbook = ET.fromstring(z.read("xl/workbook.xml"))
        rels = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
    except (zipfile.BadZipFile, KeyError, ET.ParseError):
        raise BakerHughesError(
            "download is not an .xlsx workbook; the file may have changed"
        ) from None
    sheet = next((s for s in workbook.iter(M + "sheet") if s.get("name") == SHEET), None)
    if sheet is None:
        raise BakerHughesError(f"no {SHEET!r} sheet; the report layout may have changed")
    targets = {r.get("Id"): r.get("Target") for r in rels}
    target = targets[sheet.get(R + "id")].lstrip("/")
    path = target if target.startswith("xl/") else "xl/" + target
    strings = []
    if "xl/sharedStrings.xml" in z.namelist():
        strings = ["".join(si.itertext())
                   for si in ET.fromstring(z.read("xl/sharedStrings.xml")).iter(M + "si")]

    cols: dict[str, str] | None = None
    totals: dict[tuple[str, str, str], float] = defaultdict(float)
    for _, row in ET.iterparse(z.open(path)):
        if row.tag != M + "row":
            continue
        cells = {}
        for c in row.iter(M + "c"):
            v = c.find(M + "v")
            if c.get("t") == "inlineStr":
                val = "".join(c.find(M + "is").itertext())
            else:
                val = v.text if v is not None and v.text else ""
                if c.get("t") == "s" and val:
                    val = strings[int(val)]
            cells[_col(c.get("r"))] = val.strip()
        row.clear()
        if cols is None:
            if "Country" in cells.values():
                names = {name: col for col, name in cells.items()}
                missing = [n for n in COLUMNS if n not in names]
                if missing:
                    raise BakerHughesError(f"{SHEET} has no column(s) {missing}")
                cols = {n: names[n] for n in COLUMNS}
            continue
        country = cells.get(cols["Country"], "")
        value = cells.get(cols["Rig Count Value"], "")
        if not country or value == "":
            continue  # blank padding rows at the end of the sheet
        key = (country, cells.get(cols["DrillFor"], ""),
               _publish_date(cells.get(cols["US_PublishDate"], "")))
        totals[key] += float(value)
    if cols is None:
        raise BakerHughesError(f"{SHEET} has no header row; the report layout may have changed")
    return dict(totals)


def series_rows(
    totals: dict[tuple[str, str, str], float], s: Series, start: str
) -> list[tuple[str, str, float]]:
    country, _, drill_for = s.source_id.partition("|")
    rows = sorted(
        (s.key, d, v) for (c, f, d), v in totals.items()
        if c == country and f == drill_for and d >= start
    )
    if not any(c == country and f == drill_for for c, f, _ in totals):
        raise BakerHughesError(f"no rows for {s.source_id!r} in {SHEET}")
    return rows


def run(
    conn: sqlite3.Connection,
    series: list[Series],
    start: str,
    get: Get = http_get,
) -> tuple[int, dict[str, str]]:
    """Fetch and store every series. Returns (rows upserted, {series_key: error})."""
    run_id = db.start_run(conn, SOURCE)
    try:
        page = get(PAGE).decode("utf-8", errors="replace")
        urls = [find_link(page, CURRENT)]
        if start < ARCHIVE_UNTIL:
            urls.insert(0, find_link(page, ARCHIVE))  # archive first: the current file wins
        totals: dict[tuple[str, str, str], float] = {}
        for url in urls:
            totals.update(parse_workbook(get(url)))
    except Exception as e:  # noqa: BLE001 - recorded in fetch_log, then reported
        db.finish_run(conn, run_id, 0, f"fetch failed: {e}")
        return 0, {"all": str(e)}
    rows: list[tuple[str, str, float]] = []
    failures: dict[str, str] = {}
    for s in series:
        try:
            rows.extend(series_rows(totals, s, start))
        except Exception as e:  # noqa: BLE001 - one bad series must not stop the rest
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
