# Oil-Market-Overview
iterative approach to create a dashboard that shows the oil market from drilling to prices at the pump

Self-hosted (Raspberry Pi) dashboard built only on free data: EIA, FRED, CFTC COT, Baker Hughes, Yahoo futures, JODI.

See [DESIGN.md](DESIGN.md) for constraints, sources, schema, signals, and failure modes.

## Run it on the Pi

Needs Python 3.11+ (Raspberry Pi OS bookworm has it). The fetchers use only the standard library.

```sh
sudo useradd --system --home /var/lib/oil-dash oildash
sudo git clone https://github.com/jgudbrandsson/Oil-Market-Overview /opt/oil-dash
cd /opt/oil-dash && sudo python3 -m venv .venv

# API key: free from https://www.eia.gov/opendata/register.php
sudo mkdir -p /etc/oil-dash
echo 'EIA_API_KEY=your-key' | sudo tee /etc/oil-dash/env >/dev/null
sudo chmod 600 /etc/oil-dash/env

sudo cp systemd/oil-fetch-*.service systemd/oil-fetch-*.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now oil-fetch-eia.timer oil-fetch-yahoo.timer oil-fetch-cftc.timer oil-fetch-bakerhughes.timer

# First run: a normal fetch (creates /var/lib/oil-dash), then backfill history
sudo systemctl start oil-fetch-eia.service
# (systemd-run reads the key from the file, so it never shows up in `ps`)
sudo systemd-run --wait --uid=oildash -p EnvironmentFile=/etc/oil-dash/env \
  -p WorkingDirectory=/opt/oil-dash -E OIL_DASH_DB=/var/lib/oil-dash/oil.db \
  /opt/oil-dash/.venv/bin/python -m oildash fetch eia --start 2000-01-01
# (the inventory panel's 5-year band needs at least 6 years of weekly stocks)
journalctl -u oil-fetch-eia -n 20   # look for failed series ids

# Curve: start capturing today (Yahoo's back months can't be fetched later)
sudo systemctl start oil-fetch-yahoo.service
journalctl -u oil-fetch-yahoo -n 20  # look for failed contracts
# COT positioning (no key), with two years of history for the chart
sudo systemd-run --wait --uid=oildash -p WorkingDirectory=/opt/oil-dash \
  -E OIL_DASH_DB=/var/lib/oil-dash/oil.db \
  /opt/oil-dash/.venv/bin/python -m oildash fetch cftc --start 2024-01-01
# Rig count (no key; needs curl). Before 2024 it also reads the 2013-2025 archive
sudo systemd-run --wait --uid=oildash -p WorkingDirectory=/opt/oil-dash \
  -E OIL_DASH_DB=/var/lib/oil-dash/oil.db \
  /opt/oil-dash/.venv/bin/python -m oildash fetch bakerhughes --start 2013-01-01
# EIA contracts 1-4: history 1983 to 5 Apr 2024, when EIA stopped the series.
# A one-off for a fresh database; there's no timer, since nothing new arrives.
sudo systemd-run --wait --uid=oildash -p EnvironmentFile=/etc/oil-dash/env \
  -p WorkingDirectory=/opt/oil-dash -E OIL_DASH_DB=/var/lib/oil-dash/oil.db \
  /opt/oil-dash/.venv/bin/python -m oildash fetch eia-curve --start 1983-04-01
```

Backup (the curve history exists nowhere else). Point it at a folder on a USB
disk or NAS mount, owned by `oildash`; it refuses a folder on the SD card:

```sh
sudo mkdir -p /mnt/backup/oil-dash && sudo chown oildash /mnt/backup/oil-dash
echo 'OIL_DASH_BACKUP_DIR=/mnt/backup/oil-dash' | sudo tee -a /etc/oil-dash/env >/dev/null
sudo cp systemd/oil-backup.* /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now oil-backup.timer
sudo systemctl start oil-backup.service && journalctl -u oil-backup -n 5
```

Dashboard:

```sh
sudo cp systemd/oil-dash-web.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now oil-dash-web
# Reachable only from your tailnet, over HTTPS, at https://<pi-name>.<tailnet>.ts.net/
sudo tailscale serve --bg 8710
```

Auto-deploy. After every merge to `main` that passes CI, GitHub moves the
`deploy` branch. The Pi checks it every 15 minutes, switches to the new commit,
checks that the code loads and the board answers, and goes back to the previous
commit if not:

```sh
sudo cp systemd/oil-deploy.* /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now oil-deploy.timer
journalctl -u oil-deploy -n 20      # what was deployed, or why it rolled back
```

Changed unit files are copied over automatically; new ones (a new fetcher's
timer, say) are only listed in that log, and you install them by hand as above.
To undo a deploy, revert the PR on GitHub: the revert goes through CI and
deploys like any other change.

The server binds to localhost and only reads the database. If the health
pipeline already uses `tailscale serve` on `/`, add `--set-path=/oil` instead.

## Develop

CI (GitHub Actions) runs the same lint and tests on every pull request.

```sh
pip install -e '.[dev]'
pytest && ruff check .
OIL_DASH_DB=./dev.db python -m oildash serve   # http://127.0.0.1:8710
```
