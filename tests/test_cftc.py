import json
from pathlib import Path

import pytest

from oildash import db
from oildash.config import Series
from oildash.fetchers import cftc

FIXTURES = Path(__file__).parent / "fixtures"

LONG = Series("cot_wti_mm_long", "cftc", "m_money_positions_long_all", "contracts", "W")
SHORT = Series("cot_wti_mm_short", "cftc", "m_money_positions_short_all", "contracts", "W")
OI = Series("cot_wti_oi", "cftc", "open_interest_all", "contracts", "W")
RENAMED = Series("cot_wti_mm_spread", "cftc", "m_money_positions_spread_all", "contracts", "W")


def records():
    return json.loads((FIXTURES / "cftc_wti_disagg.json").read_text())


def fake_api(pages):
    calls = []
    it = iter(pages)

    def get_json(url, params):
        calls.append(dict(params))
        p = next(it)
        if isinstance(p, Exception):
            raise p
        return p

    get_json.calls = calls
    return get_json


@pytest.fixture
def conn(tmp_path):
    c = db.connect(str(tmp_path / "oil.db"))
    db.init_db(c, [LONG, SHORT, OI, RENAMED])
    yield c
    c.close()


def test_parse_one_column_per_series_skips_blanks():
    assert cftc.parse(records(), SHORT) == [
        ("cot_wti_mm_short", "2026-12-01", 98765.0),
        ("cot_wti_mm_short", "2026-12-15", 104321.0),
    ]


def test_missing_column_raises():
    with pytest.raises(cftc.CFTCError, match="missing"):
        cftc.parse(records(), RENAMED)


def test_bad_date_raises():
    bad = records()
    bad[0]["report_date_as_yyyy_mm_dd"] = "12/01/2026"
    with pytest.raises(cftc.CFTCError, match="report_date"):
        cftc.parse(bad, LONG)


def test_non_list_response_raises():
    with pytest.raises(cftc.CFTCError, match="format"):
        cftc.fetch_records("2026-11-01", fake_api([{"error": True}]))


def test_query_filters_contract_and_window_and_paginates(monkeypatch):
    monkeypatch.setattr(cftc, "PAGE_SIZE", 2)
    rs = records()
    api = fake_api([rs[:2], rs[2:]])
    assert len(cftc.fetch_records("2026-11-01", api)) == 3
    q = api.calls[0]
    assert "cftc_contract_market_code='067651'" in q["$where"]
    assert ">= '2026-11-01T00:00:00'" in q["$where"]
    assert [c["$offset"] for c in api.calls] == [0, 2]


def test_run_writes_rows_and_the_view(conn):
    n, failures = cftc.run(conn, [LONG, SHORT, OI], "2026-11-01", fake_api([records()]))
    assert (n, failures) == (8, {})
    rows = conn.execute(
        "SELECT obs_date, mm_net, round(mm_net_pct_oi, 2) FROM v_cot_mm_net ORDER BY obs_date"
    ).fetchall()
    # 12-08 has no short figure, so no net for that week
    assert rows == [("2026-12-01", 102469.0, 5.36), ("2026-12-15", 84000.0, 4.34)]
    assert conn.execute("SELECT status FROM fetch_log").fetchall() == [("ok",)]


def test_rerun_is_idempotent(conn):
    for _ in range(2):
        cftc.run(conn, [LONG, SHORT, OI], "2026-11-01", fake_api([records()]))
    assert conn.execute("SELECT count(*) FROM observations").fetchone()[0] == 8


def test_one_bad_column_does_not_block_the_others(conn):
    n, failures = cftc.run(conn, [LONG, RENAMED], "2026-11-01", fake_api([records()]))
    assert n == 3 and list(failures) == ["cot_wti_mm_spread"]
    status, error = conn.execute("SELECT status, error FROM fetch_log").fetchone()
    assert status == "error" and error.startswith("cot_wti_mm_spread:")


def test_source_down_is_logged_and_writes_nothing(conn):
    n, failures = cftc.run(conn, [LONG], "2026-11-01",
                           fake_api([cftc.CFTCError("cannot reach host")]))
    assert n == 0 and "all" in failures
    assert conn.execute("SELECT count(*) FROM observations").fetchone()[0] == 0
    assert conn.execute("SELECT status FROM fetch_log").fetchone() == ("error",)


def test_failed_write_leaves_no_partial_data(conn, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("disk full")

    monkeypatch.setattr(db, "upsert_observations", boom)
    with pytest.raises(RuntimeError):
        cftc.run(conn, [LONG], "2026-11-01", fake_api([records()]))
    assert conn.execute("SELECT count(*) FROM observations").fetchone()[0] == 0
    assert conn.execute("SELECT status FROM fetch_log").fetchone() == ("error",)
