#!/usr/bin/env bash
# Pull-based deploy for the Pi, run by oil-deploy.timer.
#
# CI moves the `deploy` branch to each commit on main that passed lint and
# tests. This script moves /opt/oil-dash to that commit, smoke-tests it, and
# puts the previous commit back if the smoke test fails. Nothing reaches into
# the Pi: it only pulls.
#
# The body is one function called on the last line, so bash has read all of it
# before the checkout below replaces this file on disk.

main() {
    set -euo pipefail

    local dir="${OIL_DASH_DIR:-/opt/oil-dash}"
    local branch="${OIL_DASH_DEPLOY_BRANCH:-deploy}"
    local health="${OIL_DASH_HEALTH_URL:-http://127.0.0.1:8710/api/board}"
    local units_dir="${OIL_DASH_UNITS_DIR:-/etc/systemd/system}"
    local systemctl="${SYSTEMCTL:-systemctl}"
    # Smoke test runs as the service user, so it can't do more than the services can.
    local run_as="${OIL_DASH_RUN_AS-runuser -u oildash --}"
    local python="$dir/.venv/bin/python"

    cd "$dir"
    git fetch --quiet origin "$branch"
    local old new
    old=$(git rev-parse HEAD)
    new=$(git rev-parse FETCH_HEAD)
    if [ "$old" = "$new" ]; then
        exit 0
    fi
    echo "deploy: $(git log -1 --format='%h %s' "$new")"
    echo "deploy: was $(git log -1 --format='%h' "$old")"

    git checkout --quiet --detach "$new"
    install_units "$old" "$new"

    if smoke; then
        echo "deploy: ok"
        return 0
    fi

    echo "deploy: smoke test failed, rolling back to $(git log -1 --format='%h' "$old")" >&2
    git checkout --quiet --detach "$old"
    install_units "$new" "$old"
    smoke || echo "deploy: rollback smoke test also failed, check journalctl" >&2
    exit 1
}

# Copy changed unit files that are already installed, then reload systemd.
# New units are never installed or enabled here: that stays a manual step.
install_units() {
    local from="$1" to="$2" changed=0 f name
    while IFS= read -r f; do
        [ -n "$f" ] || continue
        name=$(basename "$f")
        if [ -e "$units_dir/$name" ] && [ -e "$f" ]; then
            cp "$f" "$units_dir/$name"
            changed=1
            echo "deploy: updated unit $name"
        elif [ -e "$f" ]; then
            echo "deploy: new unit $name not installed (install and enable it by hand)"
        fi
    done < <(git diff --name-only "$from" "$to" -- systemd/)
    if [ "$changed" = 1 ]; then
        $systemctl daemon-reload
    fi
}

# Code imports and the database opens (init-db is idempotent and runs before
# every fetch anyway), then the web server comes back up and answers.
smoke() {
    $run_as env OIL_DASH_DB="${OIL_DASH_DB:-/var/lib/oil-dash/oil.db}" \
        "$python" -m oildash init-db || return 1
    $systemctl restart oil-dash-web.service || return 1
    local tries=10
    while [ "$tries" -gt 0 ]; do
        if curl --silent --fail --max-time 5 --output /dev/null "$health"; then
            return 0
        fi
        tries=$((tries - 1))
        sleep 1
    done
    return 1
}

main "$@"
