-- Derived signals, computed on read. Views hold no data, so dropping and
-- recreating them on every init is safe.

DROP VIEW IF EXISTS v_brent_wti;
CREATE VIEW v_brent_wti AS
SELECT w.obs_date,
       w.value           AS wti,
       b.value           AS brent,
       b.value - w.value AS spread
FROM observations w
JOIN observations b ON b.obs_date = w.obs_date AND b.series_key = 'brent_spot'
WHERE w.series_key = 'wti_spot';

-- 3-2-1 crack in $/bbl: (2 x gasoline + 1 x diesel - 3 x crude) / 3.
-- Product prices are $/gal, so x 42 converts them to $/bbl.
DROP VIEW IF EXISTS v_crack_321;
CREATE VIEW v_crack_321 AS
SELECT w.obs_date,
       w.value AS wti,
       g.value AS gasoline_gal,
       d.value AS ulsd_gal,
       (2 * g.value * 42 + d.value * 42 - 3 * w.value) / 3 AS crack
FROM observations w
JOIN observations g ON g.obs_date = w.obs_date AND g.series_key = 'gasoline_nyh'
JOIN observations d ON d.obs_date = w.obs_date AND d.series_key = 'ulsd_nyh'
WHERE w.series_key = 'wti_spot';

-- Managed-money net position in NYMEX WTI, raw and as % of open interest
-- (normalised, so 2010 and 2026 levels compare).
DROP VIEW IF EXISTS v_cot_mm_net;
CREATE VIEW v_cot_mm_net AS
SELECT l.obs_date,
       l.value           AS mm_long,
       s.value           AS mm_short,
       l.value - s.value AS mm_net,
       100.0 * (l.value - s.value) / oi.value AS mm_net_pct_oi
FROM observations l
JOIN observations s  ON s.obs_date  = l.obs_date AND s.series_key  = 'cot_wti_mm_short'
JOIN observations oi ON oi.obs_date = l.obs_date AND oi.series_key = 'cot_wti_oi'
WHERE l.series_key = 'cot_wti_mm_long' AND oi.value > 0;

-- US oil rigs (Baker Hughes, weekly) and the change over 13 weeks. Holiday
-- weeks publish a day or two early, so "13 weeks ago" is the latest count in
-- the week ending 91 days earlier. Rigs lead production by 6-12 months.
DROP VIEW IF EXISTS v_rigs;
CREATE VIEW v_rigs AS
SELECT r.obs_date,
       r.value AS rigs,
       r.value - (SELECT p.value FROM observations p
                  WHERE p.series_key = 'rigs_oil_us_weekly'
                    AND p.obs_date <= date(r.obs_date, '-91 days')
                    AND p.obs_date >  date(r.obs_date, '-98 days')
                  ORDER BY p.obs_date DESC LIMIT 1) AS change_13w
FROM observations r
WHERE r.series_key = 'rigs_oil_us_weekly';

-- Weekly stocks against the same ISO week of the 5 years before. The level
-- means little; distance from this band is the signal (DESIGN.md §5).
-- ISO week/year come from the Thursday of the observation's week, since this
-- SQLite (3.40, bookworm) has no %V. Week 53 is compared with week 52.
-- has_2020 flags bands that still include the COVID year.
DROP VIEW IF EXISTS v_stocks_iso;
CREATE VIEW v_stocks_iso AS
SELECT series_key, obs_date, value,
       CAST(strftime('%Y', date(obs_date, '-3 days', 'weekday 4')) AS INTEGER) AS iso_year,
       MIN(52, (CAST(strftime('%j', date(obs_date, '-3 days', 'weekday 4')) AS INTEGER) - 1) / 7 + 1)
         AS iso_week
FROM observations
WHERE series_key IN ('crude_stocks_ex_spr', 'cushing_stocks', 'gasoline_stocks', 'distillate_stocks');

DROP VIEW IF EXISTS v_stocks_vs_5y;
CREATE VIEW v_stocks_vs_5y AS
SELECT c.series_key, c.obs_date, c.value,
       min(p.value) AS band_min,
       avg(p.value) AS band_avg,
       max(p.value) AS band_max,
       count(DISTINCT p.iso_year) AS band_years,
       max(p.iso_year = 2020) AS has_2020,
       c.value - avg(p.value) AS vs_avg,
       100.0 * (c.value - avg(p.value)) / avg(p.value) AS vs_avg_pct
FROM v_stocks_iso c
LEFT JOIN v_stocks_iso p
  ON p.series_key = c.series_key AND p.iso_week = c.iso_week
 AND p.iso_year BETWEEN c.iso_year - 5 AND c.iso_year - 1
 -- redundant with iso_year, but lets SQLite range-scan the primary key
 AND p.obs_date BETWEEN date(c.obs_date, '-6 years') AND c.obs_date
GROUP BY c.series_key, c.obs_date;

-- WTI curve slope per trade date: M1 minus the contract 11 months later
-- (M12), or 3 months later (M4) when Yahoo's back months are missing. By
-- delivery month, not by rank, so a gap in the strip can't shift the tenor.
-- > 0 backwardation (barrels wanted now), < 0 contango.
DROP VIEW IF EXISTS v_curve_slope;
CREATE VIEW v_curve_slope AS
WITH front AS (
    SELECT snapshot_date, min(contract_month) AS m1_month
    FROM curve_snapshots WHERE root = 'CL' GROUP BY snapshot_date
)
SELECT f.snapshot_date,
       f.m1_month,
       m1.settle AS m1,
       coalesce(m12.contract_month, m4.contract_month) AS far_month,
       coalesce(m12.settle, m4.settle) AS far,
       CASE WHEN m12.settle IS NOT NULL THEN 'M12' WHEN m4.settle IS NOT NULL THEN 'M4' END AS tenor,
       m1.settle - coalesce(m12.settle, m4.settle) AS slope,
       100.0 * (m1.settle - coalesce(m12.settle, m4.settle)) / m1.settle AS slope_pct
FROM front f
JOIN curve_snapshots m1
  ON m1.snapshot_date = f.snapshot_date AND m1.root = 'CL' AND m1.contract_month = f.m1_month
LEFT JOIN curve_snapshots m12
  ON m12.snapshot_date = f.snapshot_date AND m12.root = 'CL'
 AND m12.contract_month = strftime('%Y-%m', f.m1_month || '-01', '+11 months')
LEFT JOIN curve_snapshots m4
  ON m4.snapshot_date = f.snapshot_date AND m4.root = 'CL'
 AND m4.contract_month = strftime('%Y-%m', f.m1_month || '-01', '+3 months');

-- The signal strip (DESIGN.md §6): the latest reading of each signal and
-- which way it leans. Thresholds live here and nowhere else; tune them in
-- the `t` row. Each signal reads its own panel's data, so a stale panel
-- only marks its own signal (the board checks freshness, C6).
--   curve        M1 - M12 as % of M1: above +curve_pct tight, below -curve_pct loose
--   crude_stocks commercial crude vs 5-yr avg, %: below -stocks_pct tight, above +stocks_pct loose
--   refinery     3-2-1 crack vs its 12-month average, %: above +crack_pct tight, below -crack_pct loose
--   rigs         13-week change in US oil rigs: at or below -rigs_13w tight, at or above +rigs_13w loose
--   positioning  MM net % of OI, percentile of the last 3 years: crowding, never counted as tight
DROP VIEW IF EXISTS v_signals;
CREATE VIEW v_signals AS
WITH
t AS (SELECT 1.0 AS curve_pct, 2.0 AS stocks_pct, 10.0 AS crack_pct, 10 AS rigs_13w,
             90.0 AS crowded_pctile),
curve AS (
    SELECT snapshot_date AS as_of, slope_pct AS value, tenor AS note
    FROM v_curve_slope ORDER BY snapshot_date DESC LIMIT 1
),
-- Same band as v_stocks_vs_5y, for the latest week only: reading that view
-- here would work out the band for all 40+ years of rows (SQLite can't push a
-- subquery bound into its GROUP BY), 0.5 s on a laptop. A test checks the two agree.
crude AS (
    SELECT c.obs_date AS as_of, 100.0 * (c.value - avg(p.value)) / avg(p.value) AS value,
           avg(p.value) AS ref
    FROM (SELECT * FROM v_stocks_iso WHERE series_key = 'crude_stocks_ex_spr'
          ORDER BY obs_date DESC LIMIT 1) c
    JOIN v_stocks_iso p
      ON p.series_key = c.series_key AND p.iso_week = c.iso_week
     AND p.iso_year BETWEEN c.iso_year - 5 AND c.iso_year - 1
     AND p.obs_date BETWEEN date(c.obs_date, '-6 years') AND c.obs_date
    GROUP BY c.obs_date
),
crack AS (
    SELECT l.obs_date AS as_of, l.crack AS value,
           (SELECT avg(c.crack) FROM v_crack_321 c
            WHERE c.obs_date > date(l.obs_date, '-1 year') AND c.obs_date <= l.obs_date) AS ref
    FROM (SELECT obs_date, crack FROM v_crack_321 ORDER BY obs_date DESC LIMIT 1) l
),
rigs AS (
    SELECT obs_date AS as_of, change_13w AS value, rigs AS ref
    FROM v_rigs WHERE change_13w IS NOT NULL ORDER BY obs_date DESC LIMIT 1
),
cot AS (
    SELECT l.obs_date AS as_of, l.mm_net_pct_oi AS value,
           (SELECT 100.0 * sum(c.mm_net_pct_oi <= l.mm_net_pct_oi) / count(*) FROM v_cot_mm_net c
            WHERE c.obs_date > date(l.obs_date, '-3 years') AND c.obs_date <= l.obs_date) AS ref
    FROM (SELECT obs_date, mm_net_pct_oi FROM v_cot_mm_net ORDER BY obs_date DESC LIMIT 1) l
)
SELECT 'curve' AS signal, as_of, value, NULL AS ref, note,
       CASE WHEN value > t.curve_pct THEN 'tight' WHEN value < -t.curve_pct THEN 'loose'
            ELSE 'neutral' END AS lean, t.curve_pct AS threshold
FROM curve, t
UNION ALL
SELECT 'crude_stocks', as_of, value, ref, NULL,
       CASE WHEN value < -t.stocks_pct THEN 'tight' WHEN value > t.stocks_pct THEN 'loose'
            ELSE 'neutral' END, t.stocks_pct
FROM crude, t
UNION ALL
SELECT 'refinery', as_of, value, ref, NULL,
       CASE WHEN value > ref * (1 + t.crack_pct / 100) THEN 'tight'
            WHEN value < ref * (1 - t.crack_pct / 100) THEN 'loose' ELSE 'neutral' END, t.crack_pct
FROM crack, t
UNION ALL
SELECT 'rigs', as_of, value, ref, NULL,
       CASE WHEN value <= -t.rigs_13w THEN 'tight' WHEN value >= t.rigs_13w THEN 'loose'
            ELSE 'neutral' END, t.rigs_13w
FROM rigs, t
UNION ALL
SELECT 'positioning', as_of, value, ref, NULL,
       CASE WHEN ref >= t.crowded_pctile THEN 'crowded long'
            WHEN ref <= 100 - t.crowded_pctile THEN 'crowded short' ELSE 'not crowded' END,
       t.crowded_pctile
FROM cot, t;
