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
