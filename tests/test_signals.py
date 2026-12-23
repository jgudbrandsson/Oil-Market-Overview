"""Derived signals for #5: the 5-year stock band, the curve slope and the
curve panel. Views are plain SQL, so these tests write raw rows and read the
views, the same way the board does."""

from datetime import date, timedelta

import pytest

from oildash import config, db, web


@pytest.fixture
def conn(tmp_path):
    c = db.connect(str(tmp_path / "oil.db"))
    db.init_db(c, config.load().series)
    yield c
    c.close()


def stocks(conn, rows):
    with db.transaction(conn):
        db.upsert_observations(conn, rows, db.utcnow())


def curve(conn, day, settles, source="eia", first="2027-02"):
    y, m = map(int, first.split("-"))
    rows = []
    for i, v in enumerate(settles):
        mm = m - 1 + i
        rows.append((day, "CL", f"{y + mm // 12}-{mm % 12 + 1:02d}", v, source))
    with db.transaction(conn):
        db.upsert_curve(conn, rows)


def band(conn, day, key="crude_stocks_ex_spr"):
    return conn.execute(
        """SELECT band_min, band_avg, band_max, band_years, has_2020, vs_avg
           FROM v_stocks_vs_5y WHERE series_key = ? AND obs_date = ?""",
        (key, day),
    ).fetchone()


# --- 5-year band ------------------------------------------------------------

def same_iso_week(year, week=50):
    """The Friday of ISO week `week` in `year`: what EIA dates weekly stocks by."""
    return date.fromisocalendar(year, week, 5).isoformat()


def test_band_uses_same_iso_week_of_the_5_years_before(conn):
    rows = [("crude_stocks_ex_spr", same_iso_week(y), 400 + y - 2020) for y in range(2020, 2027)]
    rows.append(("crude_stocks_ex_spr", same_iso_week(2025, 49), 999))  # other week: ignored
    stocks(conn, rows)
    # 2026 week 50 against 2021-2025 week 50: 401..405
    assert band(conn, same_iso_week(2026)) == (401, 403, 405, 5, 0, pytest.approx(406 - 403))


def test_band_flags_2020(conn):
    stocks(conn, [("crude_stocks_ex_spr", same_iso_week(y), 400) for y in range(2019, 2026)])
    assert band(conn, same_iso_week(2025))[3:5] == (5, 1)  # 2020-2024
    assert band(conn, same_iso_week(2026)) is None  # no 2026 row written


def test_band_with_short_history_says_how_many_years(conn):
    stocks(conn, [("cushing_stocks", same_iso_week(y), 25 + y - 2024) for y in (2024, 2025, 2026)])
    assert band(conn, same_iso_week(2026), "cushing_stocks")[:4] == (25, 25.5, 26, 2)


def test_no_history_means_no_band_not_zero(conn):
    stocks(conn, [("gasoline_stocks", "2026-12-18", 220000)])
    assert band(conn, "2026-12-18", "gasoline_stocks") == (None, None, None, 0, None, None)


def test_week_53_is_compared_with_week_52(conn):
    # ISO 2020 has 53 weeks; Fri 1 Jan 2021 is 2020-W53.
    week53 = date.fromisocalendar(2020, 53, 5).isoformat()
    stocks(conn, [("crude_stocks_ex_spr", same_iso_week(y, 52), 400) for y in range(2015, 2020)]
           + [("crude_stocks_ex_spr", week53, 410)])
    assert band(conn, week53)[:4] == (400, 400, 400, 5)


# --- curve slope -------------------------------------------------------------

def slope(conn, day):
    return conn.execute(
        "SELECT m1_month, far_month, tenor, slope FROM v_curve_slope WHERE snapshot_date = ?",
        (day,),
    ).fetchone()


def test_slope_is_m1_minus_m12(conn):
    curve(conn, "2026-12-18", [70 - i for i in range(4)])
    curve(conn, "2026-12-18", [70 - i for i in range(12)][4:], "yahoo", first="2027-06")
    assert slope(conn, "2026-12-18") == ("2027-02", "2028-01", "M12", 11)


def test_slope_falls_back_to_m4_when_yahoo_is_missing(conn):
    curve(conn, "2026-12-18", [70, 71, 72, 73])
    assert slope(conn, "2026-12-18") == ("2027-02", "2027-05", "M4", -3)


def test_slope_goes_by_delivery_month_not_rank(conn):
    # A missing M8 mustn't make the 12th row "M12".
    settles = [70 - i for i in range(13)]
    curve(conn, "2026-12-18", settles)
    conn.execute("DELETE FROM curve_snapshots WHERE contract_month = '2027-09'")
    assert slope(conn, "2026-12-18") == ("2027-02", "2028-01", "M12", 11)


# --- curve panel -------------------------------------------------------------

def test_curve_panel_today_month_and_year_ago(conn):
    curve(conn, "2026-12-18", [70, 69, 68, 67] + [66] * 8)
    curve(conn, "2026-11-17", [60, 61, 62, 63], first="2027-01")  # nearest to 18 Nov
    curve(conn, "2026-11-10", [50, 50, 50, 50], first="2027-01")  # further off: not used
    curve(conn, "2025-12-18", [80, 80, 80, 80], first="2026-02")
    c = web.board(conn, date(2026, 12, 21))["curve"]
    assert [(s["label"], s["date"], len(s["curve"])) for s in c["snapshots"]] == [
        ("Today", "2026-12-18", 12),
        ("1 month ago", "2026-11-17", 4),
        ("1 year ago", "2025-12-18", 4),
    ]
    assert c["slope"]["tenor"] == "M12" and c["slope"]["slope"] == 4
    assert c["snapshots"][0]["curve"][0] == ["2027-02", 70]


def test_comparison_takes_a_snapshot_just_after_its_date(conn):
    # Seen on the Pi: Yahoo began on 23 Nov, the day after "1 month ago" (22 Nov).
    curve(conn, "2026-12-22", [70] * 12, "yahoo")
    curve(conn, "2026-11-23", [65] * 12, "yahoo", first="2027-01")
    snaps = web.board(conn, date(2026, 12, 23))["curve"]["snapshots"]
    assert snaps[1]["date"] == "2026-11-23"


def test_old_history_is_not_passed_off_as_a_recent_comparison(conn):
    # Seen on the Pi: EIA's futures stop on 5 Apr 2024 and Yahoo starts on
    # 23 Nov 2026, so "1 year ago" must not fall back to April 2024.
    curve(conn, "2024-04-05", [86, 85, 84, 83], first="2024-05")
    curve(conn, "2026-11-23", [65] * 12, "yahoo", first="2027-01")
    curve(conn, "2026-12-22", [70] * 12, "yahoo")
    snaps = web.board(conn, date(2026, 12, 23))["curve"]["snapshots"]
    year = snaps[2]
    assert year["label"] == "1 year ago" and year["curve"] == [] and year["date"] is None
    assert year["available_from"] == "2027-11-23"
    assert snaps[1]["available_from"] is None


def test_curve_panel_without_history_is_stale(conn):
    b = web.board(conn, date(2026, 12, 21))
    assert b["curve"] == {"snapshots": [], "slope": None}
    assert b["panels"]["curve"]["status"] == "stale"


def test_yahoo_failure_notes_at_once_and_stales_only_the_curve_later(conn):
    curve(conn, "2026-12-18", [70] * 12, "yahoo")
    db.finish_run(conn, db.start_run(conn, "yahoo"), 0, "fetch failed: HTTP 429")
    panels = web.board(conn, date(2026, 12, 21))["panels"]
    assert panels["curve"]["status"] == "fresh"
    assert panels["curve"]["errors"][0]["source"] == "yahoo"
    assert panels["inventories"]["errors"] == []  # C6: only the curve panel hears about it
    later = web.board(conn, date(2026, 12, 29))["panels"]["curve"]
    assert later["status"] == "stale" and later["errors"][0]["source"] == "yahoo"


def test_curve_goes_stale_after_ten_days(conn):
    curve(conn, (date(2026, 12, 21) - timedelta(days=11)).isoformat(), [70, 69, 68, 67])
    assert web.board(conn, date(2026, 12, 21))["panels"]["curve"]["status"] == "stale"


# --- signal strip ------------------------------------------------------------

def signals(conn):
    return {s["signal"]: s for s in web.board(conn, date(2026, 12, 21))["signals"]}


def test_every_signal_is_listed_even_without_data(conn):
    s = signals(conn)
    assert list(s) == ["curve", "crude_stocks", "refinery", "rigs", "positioning"]
    assert all(v["lean"] is None for v in s.values())
    assert s["rigs"]["panel"] == "supply"


@pytest.mark.parametrize("m12, lean", [(69.0, "tight"), (70.5, "neutral"), (72.0, "loose")])
def test_curve_signal_thresholds(conn, m12, lean):
    curve(conn, "2026-12-18", [70.0] * 11 + [m12])  # M1 70: +1.4%, -0.7%, -2.9% of M1
    assert signals(conn)["curve"]["lean"] == lean


def test_crude_signal_matches_the_band_view(conn):
    rows = [("crude_stocks_ex_spr", same_iso_week(y), 400.0) for y in range(2021, 2026)]
    rows.append(("crude_stocks_ex_spr", same_iso_week(2026), 390.0))  # -2.5% vs avg
    stocks(conn, rows)
    s = signals(conn)["crude_stocks"]
    view = conn.execute(
        """SELECT vs_avg_pct, band_avg FROM v_stocks_vs_5y
           WHERE series_key = 'crude_stocks_ex_spr' AND obs_date = ?""",
        (same_iso_week(2026),),
    ).fetchone()
    assert (s["value"], s["ref"]) == pytest.approx(view)
    assert s["lean"] == "tight" and s["as_of"] == same_iso_week(2026)


@pytest.mark.parametrize("change, lean", [(-10, "tight"), (-9, "neutral"), (9, "neutral"),
                                          (10, "loose")])
def test_rig_signal_thresholds(conn, change, lean):
    stocks(conn, [("rigs_oil_us_weekly", "2026-09-18", 400),
                  ("rigs_oil_us_weekly", "2026-12-18", 400 + change)])
    assert signals(conn)["rigs"]["lean"] == lean


def test_refinery_signal_compares_with_12_month_average(conn):
    rows = []
    for i in range(300):
        day = (date(2026, 12, 18) - timedelta(days=i)).isoformat()
        crude = 70.0 if i else 60.0  # last day: crack $10 wider
        rows += [("wti_spot", day, crude), ("gasoline_nyh", day, 2.0), ("ulsd_nyh", day, 2.0)]
    stocks(conn, rows)
    s = signals(conn)["refinery"]
    assert s["value"] == pytest.approx(84 - 60) and s["lean"] == "tight"


def test_positioning_is_a_crowding_check_not_a_lean(conn):
    rows = []
    for w in range(150):
        day = (date(2026, 12, 15) - timedelta(weeks=w)).isoformat()
        long_ = 300_000 if w == 0 else 100_000 + w * 100  # latest is the 3-year high
        rows += [("cot_wti_mm_long", day, long_), ("cot_wti_mm_short", day, 50_000),
                 ("cot_wti_oi", day, 2_000_000)]
    stocks(conn, rows)
    s = signals(conn)["positioning"]
    assert s["lean"] == "crowded long" and s["ref"] == 100
