"""Runs deploy/pi-deploy.sh against throwaway git repos, with systemctl stubbed.

The fake app's `python -m oildash init-db` succeeds or fails depending on the
commit, which is how a broken deploy is simulated.
"""

import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "deploy" / "pi-deploy.sh"
GOOD = "import sys; sys.exit(0)\n"
BROKEN = "raise SystemExit('broken build')\n"


def git(cwd, *args):
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


class Health(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args):
        pass


@pytest.fixture
def health_url():
    server = HTTPServer(("127.0.0.1", 0), Health)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}/api/board"
    server.shutdown()


@pytest.fixture
def setup(tmp_path, health_url):
    """origin repo (what CI pushes), the Pi's checkout, a units dir, a systemctl stub."""
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-q", "-b", "main")
    git(origin, "config", "user.email", "t@example.com")
    git(origin, "config", "user.name", "t")
    (origin / "oildash").mkdir()
    (origin / "systemd").mkdir()
    (origin / ".gitignore").write_text(".venv/\n")
    (origin / "systemd" / "oil-dash-web.service").write_text("v1\n")

    def commit(main_py, msg, files=None):
        (origin / "oildash" / "__main__.py").write_text(main_py)
        for name, text in (files or {}).items():
            (origin / name).write_text(text)
        git(origin, "add", "-A")
        git(origin, "commit", "-q", "-m", msg)
        git(origin, "branch", "-f", "deploy", "HEAD")  # what CI's promote job does
        return git(origin, "rev-parse", "HEAD")

    first = commit(GOOD, "first")
    pi = tmp_path / "pi"
    git(tmp_path, "clone", "-q", str(origin), str(pi))
    (pi / ".venv" / "bin").mkdir(parents=True)
    (pi / ".venv" / "bin" / "python").symlink_to(sys.executable)

    units = tmp_path / "units"
    units.mkdir()
    (units / "oil-dash-web.service").write_text("v1\n")
    log = tmp_path / "systemctl.log"
    stub = tmp_path / "systemctl"
    stub.write_text(f'#!/bin/sh\necho "$@" >> {log}\n')
    stub.chmod(0o755)

    env = {
        **os.environ,
        "OIL_DASH_DIR": str(pi),
        "OIL_DASH_HEALTH_URL": health_url,
        "OIL_DASH_UNITS_DIR": str(units),
        "OIL_DASH_DB": str(tmp_path / "oil.db"),
        "OIL_DASH_RUN_AS": "",
        "SYSTEMCTL": str(stub),
    }

    def deploy():
        return subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True)

    def calls():
        return log.read_text().splitlines() if log.exists() else []

    return {"commit": commit, "deploy": deploy, "pi": pi, "units": units,
            "calls": calls, "first": first}


def test_nothing_new_does_nothing(setup):
    r = setup["deploy"]()
    assert r.returncode == 0, r.stderr
    assert r.stdout == ""
    assert setup["calls"]() == []


def test_good_commit_is_deployed(setup):
    new = setup["commit"](GOOD + "# v2\n", "second")
    r = setup["deploy"]()
    assert r.returncode == 0, r.stderr
    assert git(setup["pi"], "rev-parse", "HEAD") == new
    assert "deploy: ok" in r.stdout
    assert setup["calls"]() == ["restart oil-dash-web.service"]


def test_broken_commit_is_rolled_back(setup):
    setup["commit"](BROKEN, "broken")
    r = setup["deploy"]()
    assert r.returncode == 1
    assert "rolling back" in r.stderr
    assert git(setup["pi"], "rev-parse", "HEAD") == setup["first"]


def test_changed_installed_unit_is_copied_and_new_unit_is_not(setup):
    setup["commit"](GOOD, "units", {
        "systemd/oil-dash-web.service": "v2\n",
        "systemd/oil-new.timer": "new\n",
    })
    r = setup["deploy"]()
    assert r.returncode == 0, r.stderr
    assert (setup["units"] / "oil-dash-web.service").read_text() == "v2\n"
    assert not (setup["units"] / "oil-new.timer").exists()
    assert "new unit oil-new.timer not installed" in r.stdout
    assert setup["calls"]() == ["daemon-reload", "restart oil-dash-web.service"]


def test_rollback_restores_units_too(setup):
    setup["commit"](BROKEN, "broken with unit change", {"systemd/oil-dash-web.service": "v2\n"})
    r = setup["deploy"]()
    assert r.returncode == 1
    assert (setup["units"] / "oil-dash-web.service").read_text() == "v1\n"
