"""Baker Hughes parser tests.

The real report is an 8 MB .xlsx, too big to commit, so `workbook()` builds a
small one with the same structure as seen on the Pi: a "NAM Weekly" sheet
reached through the workbook relationships, ten title rows, a header row,
shared strings, Excel serial publish dates and blank padding rows at the end.
"""

import io
import zipfile
from pathlib import Path

import pytest

from oildash import db
from oildash.config import Series
from oildash.fetchers import bakerhughes as bh

FIXTURES = Path(__file__).parent / "fixtures"
PAGE = (FIXTURES / "bakerhughes_page.html").read_bytes()
CURRENT_URL = "https://rigcount.bakerhughes.com/static-files/2572201b-a707-4c7b-aee9-38b927a4a587"
ARCHIVE_URL = "https://rigcount.bakerhughes.com/static-files/e98bcf83-c458-4a88-8f35-4ac4d77628bb"

US_OIL = Series("rigs_oil_us_weekly", "bakerhughes", "UNITED STATES|Oil", "count", "W")
CA_OIL = Series("rigs_oil_ca_weekly", "bakerhughes", "CANADA|Oil", "count", "W")
MEXICO = Series("rigs_oil_mx_weekly", "bakerhughes", "MEXICO|Oil", "count", "W")

HEADER = ["Country", "County", "Basin", "GOM", "DrillFor", "Location",
          "State/Province", "Trajectory", "Year", "Month", "US_PublishDate", "Rig Count Value"]


def rig(country, county, drill_for, serial, count):
    """One sheet row; only the columns the parser reads vary."""
    return [country, county, "Permian", "No", drill_for, "Land", "TEXAS", "Horizontal",
            2026, 12, serial, count]


# 46374 = Fri 18 Dec 2026, 46367 = Fri 11 Dec 2026 (Excel serials), 45898 = Fri 29 Aug 2025
US = "UNITED STATES"
ROWS = [
    rig("CANADA", "Central Alberta", "Oil", 46367, 2),
    rig(US, "MCKENZIE", "Oil", 46367, 8),
    rig(US, "REEVES", "Oil", 46367, 30),
    rig(US, "REEVES", "Gas", 46367, 4),
    rig(US, "MCKENZIE", "Oil", 46374, 9),
    rig(US, "REEVES", "Oil", 46374, 31),
]


def col(i):
    return "ABCDEFGHIJKLMNOP"[i]


def workbook(rows=ROWS, header=HEADER, sheet_name="NAM Weekly", padding=3):
    strings: list[str] = []

    def cell(ref, v):
        if isinstance(v, (int, float)):
            return f'<c r="{ref}"><v>{v}</v></c>'
        if v not in strings:
            strings.append(v)
        return f'<c r="{ref}" t="s"><v>{strings.index(v)}</v></c>'

    xml_rows = [f'<row r="1">{cell("E1", "NORTH AMERICA Weekly Rig Count")}</row>']
    xml_rows += [f'<row r="{r}"><c r="A{r}"/></row>' for r in range(2, 11)]

    def row(n, values):
        cells = "".join(cell(f"{col(i)}{n}", v) for i, v in enumerate(values))
        return f'<row r="{n}">{cells}</row>'

    xml_rows.append(row(11, header))
    xml_rows += [row(n, values) for n, values in enumerate(rows, start=12)]
    for n in range(12 + len(rows), 12 + len(rows) + padding):
        xml_rows.append(f'<row r="{n}"><c r="M{n}"/></row>')
    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    rns = 'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("xl/workbook.xml", f'<workbook {ns} {rns}><sheets>'
                   f'<sheet name="NAM Summary" sheetId="1" r:id="rId1"/>'
                   f'<sheet name="{sheet_name}" sheetId="6" r:id="rId6"/></sheets></workbook>')
        z.writestr("xl/_rels/workbook.xml.rels",
                   '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rId1" Target="worksheets/sheet1.xml"/>'
                   '<Relationship Id="rId6" Target="/xl/worksheets/sheet6.xml"/></Relationships>')
        z.writestr("xl/worksheets/sheet1.xml", f"<worksheet {ns}><sheetData/></worksheet>")
        data = "".join(xml_rows)
        z.writestr("xl/worksheets/sheet6.xml",
                   f"<worksheet {ns}><sheetData>{data}</sheetData></worksheet>")
        sst = "".join(f"<si><t>{s}</t></si>" for s in strings)
        z.writestr("xl/sharedStrings.xml", f"<sst {ns}>{sst}</sst>")
    return buf.getvalue()


def fake_get(files):
    calls = []

    def get(url):
        calls.append(url)
        r = files[url]
        if isinstance(r, Exception):
            raise r
        return r

    get.calls = calls
    return get


@pytest.fixture
def conn(tmp_path):
    c = db.connect(str(tmp_path / "oil.db"))
    db.init_db(c, [US_OIL, CA_OIL, MEXICO])
    yield c
    c.close()


def test_find_links_by_text():
    page = PAGE.decode()
    assert bh.find_link(page, bh.CURRENT) == CURRENT_URL
    assert bh.find_link(page, bh.ARCHIVE) == ARCHIVE_URL


def test_missing_link_raises():
    with pytest.raises(bh.BakerHughesError, match="no link"):
        bh.find_link("<a href='/x'>Something else</a>", bh.CURRENT)


def test_parse_sums_counties_per_week_and_skips_padding():
    totals = bh.parse_workbook(workbook())
    assert totals[("UNITED STATES", "Oil", "2026-12-11")] == 38
    assert totals[("UNITED STATES", "Oil", "2026-12-18")] == 40
    assert totals[("UNITED STATES", "Gas", "2026-12-11")] == 4
    assert totals[("CANADA", "Oil", "2026-12-11")] == 2


def test_publish_dates():
    assert bh._publish_date("45898") == "2025-08-29"
    assert bh._publish_date("18/12/2026") == "2026-12-18"
    with pytest.raises(bh.BakerHughesError):
        bh._publish_date("Dec 18")


@pytest.mark.parametrize("kwargs, match", [
    ({"sheet_name": "NAM Weekly v2"}, "no 'NAM Weekly' sheet"),
    ({"header": [h.replace("DrillFor", "Drill For") for h in HEADER]}, "no column"),
])
def test_layout_change_raises(kwargs, match):
    with pytest.raises(bh.BakerHughesError, match=match):
        bh.parse_workbook(workbook(**kwargs))


def test_not_a_workbook_raises():
    with pytest.raises(bh.BakerHughesError, match="not an .xlsx"):
        bh.parse_workbook(b"<html>Access denied</html>")


def test_run_writes_window_and_skips_archive(conn):
    get = fake_get({bh.PAGE: PAGE, CURRENT_URL: workbook()})
    n, failures = bh.run(conn, [US_OIL], "2026-12-15", get)
    assert (n, failures) == (1, {})
    assert get.calls == [bh.PAGE, CURRENT_URL]
    rows = conn.execute("SELECT obs_date, value FROM observations").fetchall()
    assert rows == [("2026-12-18", 40.0)]


def test_backfill_reads_archive_first_and_current_wins(conn):
    archive = workbook([rig(US, "MCKENZIE", "Oil", 45898, 50),
                        rig(US, "MCKENZIE", "Oil", 46367, 99)])
    get = fake_get({bh.PAGE: PAGE, ARCHIVE_URL: archive, CURRENT_URL: workbook()})
    bh.run(conn, [US_OIL], "2013-01-01", get)
    assert get.calls == [bh.PAGE, ARCHIVE_URL, CURRENT_URL]
    assert dict(conn.execute("SELECT obs_date, value FROM observations")) == {
        "2025-08-29": 50.0, "2026-12-11": 38.0, "2026-12-18": 40.0}


def test_rerun_is_idempotent(conn):
    for _ in range(2):
        get = fake_get({bh.PAGE: PAGE, CURRENT_URL: workbook()})
        bh.run(conn, [US_OIL, CA_OIL], "2026-12-01", get)
    assert conn.execute("SELECT count(*) FROM observations").fetchone()[0] == 3


def test_one_missing_series_does_not_block_the_others(conn):
    n, failures = bh.run(conn, [US_OIL, MEXICO], "2026-12-01",
                         fake_get({bh.PAGE: PAGE, CURRENT_URL: workbook()}))
    assert n == 2 and list(failures) == ["rigs_oil_mx_weekly"]


def test_site_refusing_is_logged_and_writes_nothing(conn):
    refused = bh.BakerHughesError("curl exit 22: The requested URL returned error: 403")
    get = fake_get({bh.PAGE: refused})
    n, failures = bh.run(conn, [US_OIL], "2026-12-01", get)
    assert n == 0 and "403" in failures["all"]
    assert conn.execute("SELECT count(*) FROM observations").fetchone()[0] == 0
    status, error = conn.execute("SELECT status, error FROM fetch_log").fetchone()
    assert status == "error" and error.startswith("fetch failed:")


def test_v_rigs_13_week_change_tolerates_holiday_weeks(conn):
    rows = [("rigs_oil_us_weekly", "2026-09-17", 400),  # Thursday: holiday-week release
            ("rigs_oil_us_weekly", "2026-12-18", 410)]
    with db.transaction(conn):
        db.upsert_observations(conn, rows, db.utcnow())
    view = conn.execute("SELECT obs_date, rigs, change_13w FROM v_rigs ORDER BY obs_date")
    assert view.fetchall() == [("2026-09-17", 400.0, None), ("2026-12-18", 410.0, 10.0)]
