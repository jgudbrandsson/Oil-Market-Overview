"""Read-only dashboard server.

    GET /            the board (dashboard/index.html)
    GET /api/board   everything the board shows, as one JSON document

Opens the database read-only on every request, so it can never write and a
fetch running at the same time is never blocked (WAL).
"""

import json
import sqlite3
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import db

PAGE = Path(__file__).resolve().parent.parent / "dashboard" / "index.html"

# Which series each panel depends on. A panel is stale if any of them is.
PANELS = {
    "price": ["wti_spot", "brent_spot", "gasoline_nyh", "ulsd_nyh"],
    "inventories": [
        "crude_stocks_ex_spr", "cushing_stocks", "gasoline_stocks", "distillate_stocks"
    ],
    "supply": ["rigs_oil_us_weekly", "us_crude_prod"],
    "positioning": ["cot_wti_mm_long", "cot_wti_mm_short", "cot_wti_oi"],
}

# Oldest acceptable data point, in days, by publication frequency. EIA releases
# its daily spot prices once a week (Wednesday, data through about Monday), so a
# healthy daily series is up to 9 days old the morning before a release, plus a
# holiday. Weekly stocks end on a Friday and come out the next Wednesday: up to
# 12 days old before the following release, plus a holiday delay. COT is dated
# Tuesday and published Friday: 10 days old before the next report. Monthly
# series are dated the 1st of the month and often published 1-2 months later.
MAX_AGE_DAYS = {"D": 10, "W": 14, "M": 95}

PRICE_DAYS = 365
STOCK_DAYS = 371  # 53 weeks, so the 1-year-ago week is included
RIG_DAYS = 3 * 366  # three years: one cycle of drilling up or down
COT_DAYS = 2 * 371  # two years of weekly reports
CURVE_MONTHS = 12  # M1..M12
# A comparison curve is the snapshot nearest its target date (1 month, 1 year
# before today's), within this many days either side. Anything further off
# would compare against a different moment, so the line is left out instead.
CURVE_MATCH_DAYS = 7


def _rows(conn: sqlite3.Connection, sql: str, *params) -> list[tuple]:
    return conn.execute(sql, params).fetchall()


def freshness(conn: sqlite3.Connection, keys: list[str], today: date) -> dict:
    """Panel status: 'fresh' or 'stale', the date the data is complete through,
    and the error from the source's latest run if that run failed."""
    stale_keys, last_dates, sources = [], [], set()
    for key in keys:
        row = conn.execute(
            """SELECT s.frequency, s.source, max(o.obs_date)
               FROM series s LEFT JOIN observations o ON o.series_key = s.series_key
               WHERE s.series_key = ? GROUP BY s.series_key""",
            (key,),
        ).fetchone()
        if row is None or row[2] is None:
            stale_keys.append(key)
            if row:
                sources.add(row[1])
            continue
        frequency, source, last = row
        sources.add(source)
        last_dates.append(last)
        if (today - date.fromisoformat(last)).days > MAX_AGE_DAYS[frequency]:
            stale_keys.append(key)
    all_keys = [k for (k,) in conn.execute("SELECT series_key FROM series")]
    errors = []
    for source in sorted(sources):
        run = conn.execute(
            """SELECT status, finished_at, error FROM fetch_log
               WHERE source = ? ORDER BY run_id DESC LIMIT 1""",
            (source,),
        ).fetchone()
        if run and run[0] == "error" and _concerns(run[2] or "", keys, all_keys):
            errors.append({"source": source, "at": run[1], "error": run[2]})
    return {
        "status": "stale" if stale_keys else "fresh",
        "through": min(last_dates) if last_dates else None,
        "stale_series": stale_keys,
        "errors": errors,
    }


def _last_curve_date(conn: sqlite3.Connection) -> str | None:
    sql = "SELECT max(snapshot_date) FROM curve_snapshots WHERE root = 'CL'"
    return conn.execute(sql).fetchone()[0]


def curve_freshness(conn: sqlite3.Connection, today: date) -> dict:
    """The curve panel reads curve_snapshots, not observations. It is stale
    when no WTI settle has arrived for longer than a daily series may lag.
    Since EIA's futures series ended (5 Apr 2024), Yahoo is the only live
    source: a failed run shows as a note at once and stales the panel once
    the last snapshot is too old. EIA's failures stay listed in case its
    fetcher is run for history (DESIGN.md §2)."""
    last = _last_curve_date(conn)
    stale = last is None or (today - date.fromisoformat(last)).days > MAX_AGE_DAYS["D"]
    errors = []
    for source in ("eia_curve", "yahoo"):
        run = conn.execute(
            """SELECT status, finished_at, error FROM fetch_log
               WHERE source = ? ORDER BY run_id DESC LIMIT 1""",
            (source,),
        ).fetchone()
        if run and run[0] == "error":
            errors.append({"source": source, "at": run[1], "error": run[2]})
    return {
        "status": "stale" if stale else "fresh",
        "through": last,
        "stale_series": ["WTI futures curve"] if stale else [],
        "errors": errors,
    }


def _curve(conn: sqlite3.Connection) -> dict:
    """Today's WTI curve, the curves one month and one year before it, and the
    slope. Curves are lists of [delivery month, settle] from M1 on."""
    last = _last_curve_date(conn)
    if last is None:
        return {"snapshots": [], "slope": None}

    def strip(day: str) -> list[list]:
        return [list(r) for r in _rows(
            conn,
            """SELECT contract_month, settle FROM curve_snapshots
               WHERE root = 'CL' AND snapshot_date = ? ORDER BY contract_month LIMIT ?""",
            day, CURVE_MONTHS,
        )]

    snapshots = [{"label": "Today", "date": last, "curve": strip(last), "available_from": None}]
    for label, back, ahead in (("1 month ago", "-1 month", "+1 month"),
                               ("1 year ago", "-1 year", "+1 year")):
        target, day = conn.execute(
            """SELECT date(:last, :back),
                      (SELECT snapshot_date FROM curve_snapshots
                       WHERE root = 'CL' AND snapshot_date
                             BETWEEN date(:last, :back, :lo) AND date(:last, :back, :hi)
                       ORDER BY abs(julianday(snapshot_date) - julianday(date(:last, :back))),
                                snapshot_date
                       LIMIT 1)""",
            {"last": last, "back": back,
             "lo": f"-{CURVE_MATCH_DAYS} days", "hi": f"+{CURVE_MATCH_DAYS} days"},
        ).fetchone()
        if day:
            snapshots.append({"label": label, "date": day, "curve": strip(day),
                              "available_from": None})
            continue
        # No match yet: the first snapshot after the window, moved forward by
        # the same shift, is the earliest day this comparison can be drawn.
        (available,) = conn.execute(
            """SELECT date(min(snapshot_date), :ahead) FROM curve_snapshots
               WHERE root = 'CL' AND snapshot_date > date(:target, :hi)""",
            {"ahead": ahead, "target": target, "hi": f"+{CURVE_MATCH_DAYS} days"},
        ).fetchone()
        snapshots.append({"label": label, "date": None, "curve": [], "available_from": available})
    slope = conn.execute(
        """SELECT m1_month, m1, far_month, far, tenor, slope, slope_pct
           FROM v_curve_slope WHERE snapshot_date = ?""",
        (last,),
    ).fetchone()
    keys = ("m1_month", "m1", "far_month", "far", "tenor", "slope", "slope_pct")
    return {"snapshots": snapshots, "slope": dict(zip(keys, slope, strict=True)) if slope else None}


# Which panel each signal reads, so the strip can mark a signal whose panel is
# stale instead of counting old data (C6: one stale source, one stale card).
SIGNAL_PANELS = {
    "curve": "curve",
    "crude_stocks": "inventories",
    "refinery": "price",
    "rigs": "supply",
    "positioning": "positioning",
}


def _signals(conn: sqlite3.Connection) -> list[dict]:
    """Latest reading and lean of each signal, thresholds from v_signals."""
    keys = ("signal", "as_of", "value", "ref", "note", "lean", "threshold")
    rows = {r[0]: dict(zip(keys, r, strict=True)) for r in _rows(conn, "SELECT * FROM v_signals")}
    # Every signal is listed, with lean None when its data doesn't exist yet.
    return [
        {**rows.get(name, dict.fromkeys(keys) | {"signal": name}), "panel": panel}
        for name, panel in SIGNAL_PANELS.items()
    ]


def _concerns(error: str, panel_keys: list[str], all_keys: list[str]) -> bool:
    """A failed run's error belongs on a panel if it names one of the panel's
    series, or names no series at all (the whole run failed)."""
    named = [k for k in all_keys if f"{k}:" in error]
    return not named or any(k in panel_keys for k in named)


def board(conn: sqlite3.Connection, today: date) -> dict:
    price_from = (today - timedelta(days=PRICE_DAYS)).isoformat()
    stock_from = (today - timedelta(days=STOCK_DAYS)).isoformat()
    spot = _rows(
        conn,
        """SELECT obs_date, wti, brent, spread FROM v_brent_wti
           WHERE obs_date >= ? ORDER BY obs_date""",
        price_from,
    )
    crack = _rows(
        conn,
        "SELECT obs_date, crack FROM v_crack_321 WHERE obs_date >= ? ORDER BY obs_date",
        price_from,
    )
    stocks = {}
    for key in PANELS["inventories"]:
        # [date, level, band min, avg, max, years in band, band includes 2020],
        # kbbl -> million barrels. The band is null for weeks without history.
        stocks[key] = [
            [d, *(None if v is None else v / 1000 for v in vals), years, bool(has_2020)]
            for d, *vals, years, has_2020 in _rows(
                conn,
                """SELECT obs_date, value, band_min, band_avg, band_max, band_years, has_2020
                   FROM v_stocks_vs_5y
                   WHERE series_key = ? AND obs_date >= ? ORDER BY obs_date""",
                key,
                stock_from,
            )
        ]
    rigs = _rows(
        conn,
        "SELECT obs_date, rigs, change_13w FROM v_rigs WHERE obs_date >= ? ORDER BY obs_date",
        (today - timedelta(days=RIG_DAYS)).isoformat(),
    )
    production = [
        [d, v / 1000]  # kbbl/d -> million b/d
        for d, v in _rows(
            conn,
            """SELECT obs_date, value FROM observations
               WHERE series_key = 'us_crude_prod' AND obs_date >= ? ORDER BY obs_date""",
            stock_from,
        )
    ]
    cot = _rows(
        conn,
        """SELECT obs_date, mm_net_pct_oi, mm_net, mm_long, mm_short FROM v_cot_mm_net
           WHERE obs_date >= ? ORDER BY obs_date""",
        (today - timedelta(days=COT_DAYS)).isoformat(),
    )
    return {
        "today": today.isoformat(),
        "panels": {
            **{name: freshness(conn, keys, today) for name, keys in PANELS.items()},
            "curve": curve_freshness(conn, today),
        },
        "price": {
            "spot": [list(r) for r in spot],
            "crack": [list(r) for r in crack],
        },
        "signals": _signals(conn),
        "curve": _curve(conn),
        "inventories": stocks,
        "supply": {"rigs": [list(r) for r in rigs], "production": production},
        "positioning": [list(r) for r in cot],
    }


def make_handler(db_path: str):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - http.server naming
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                self._send(200, "text/html; charset=utf-8", PAGE.read_bytes())
            elif path == "/api/board":
                try:
                    conn = db.connect(db_path, readonly=True)
                except sqlite3.OperationalError:
                    self._json(503, {"error": "No database yet. Run the first fetch."})
                    return
                try:
                    self._json(200, board(conn, date.today()))
                except sqlite3.OperationalError as e:
                    self._json(503, {"error": f"Database not ready: {e}"})
                finally:
                    conn.close()
            else:
                self._send(404, "text/plain", b"not found")

        def _json(self, code: int, body: dict) -> None:
            self._send(code, "application/json", json.dumps(body).encode())

        def _send(self, code: int, ctype: str, body: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_request(self, code="-", size="-"):  # quieter journal: errors only
            if str(code)[:1] in ("4", "5"):
                super().log_request(code, size)

    return Handler


def serve(db_path: str, host: str, port: int) -> None:
    server = ThreadingHTTPServer((host, port), make_handler(db_path))
    print(f"oil-dash serving on http://{host}:{port}")
    server.serve_forever()
