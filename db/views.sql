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
