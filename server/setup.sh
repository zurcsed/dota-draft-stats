#!/bin/bash
# Run as root on Ubuntu/Debian. A normal run installs and starts the collector.
# For a reviewed rollout use --stage, run the changed services manually, inspect
# the published files and logs, then use --activate to start the same checkout.
# Keep one KEY=value per line in /etc/dota-collector.env. Never source this file.
set -euo pipefail

APP=/opt/dota-collector
REPO=https://github.com/zurcsed/dota-draft-stats.git
ENV_FILE=/etc/dota-collector.env
mode="${1:-}"
if (( $# > 1 )) || [[ -n "$mode" && "$mode" != --stage && "$mode" != --activate ]]; then
    echo "Usage: bash setup.sh [--stage|--activate]" >&2
    exit 2
fi

# Match the last assignment, including an explicit reset to an empty value.
configured() {
    awk -v key="$1" '
        $0 ~ "^[[:space:]]*" key "=" {
            value = substr($0, index($0, "=") + 1)
            gsub(/^[[:space:]"\047]+|[[:space:]"\047]+$/, "", value)
        }
        END { exit (value == "" || value == "PUT_THE_KEY_HERE") }
    ' "$ENV_FILE"
}

telegram_configured() {
    configured TG_API_ID && configured TG_API_HASH && configured TG_SESSION
}

telegram_ready() {
    runuser -u collector -- "$APP/.venv/bin/python" -c 'from telethon.sessions import StringSession' 2>/dev/null
}

# Stop only the timer. A running fetch is allowed to finish.
pause_timer() {
    if systemctl is-active --quiet "$1" || systemctl is-enabled --quiet "$1"; then
        systemctl disable --now "$1"
    fi
}

if [[ "$mode" != --activate ]]; then
    if ! command -v python3 >/dev/null || ! command -v git >/dev/null; then
        apt-get update -y
        apt-get install -y python3 git
    fi
    id collector >/dev/null 2>&1 || useradd --system --create-home --shell /usr/sbin/nologin collector
    if [[ ! -f "$ENV_FILE" ]]; then
        (umask 077; echo 'STEAM_API_KEY=PUT_THE_KEY_HERE' > "$ENV_FILE")
    fi
    chown root:collector "$ENV_FILE"
    chmod 640 "$ENV_FILE"

    if [[ "$mode" == --stage ]]; then
        for job in protracker-fetch carnival-fetch feed-mirror valve-mmr-pilot gh-feed-ping; do
            pause_timer "$job.timer"
        done
    fi
    if [[ -d "$APP/.git" ]]; then
        chown -R collector:collector "$APP"
        runuser -u collector -- git -C "$APP" pull --ff-only
    else
        git clone "$REPO" "$APP"
    fi
    mkdir -p "$APP/cache" "$APP/logs" "$APP/public"
    touch "$APP/public/index.html"  # Suppress the directory listing on port 8080.
    chown -R collector:collector "$APP"

    if telegram_configured; then
        if [[ ! -x "$APP/.venv/bin/python" ]]; then
            apt-get update -y
            apt-get install -y python3-venv
            runuser -u collector -- python3 -m venv "$APP/.venv"
        fi
        if ! telegram_ready; then
            runuser -u collector -- "$APP/.venv/bin/python" -m pip install 'telethon>=1.30,<2'
        fi
    fi

    for job in valve-collect valve-serve launch-count; do
        install -m 644 "$APP/server/$job.service" /etc/systemd/system/
    done
    for job in valve-export valve-draft-weekly protracker-fetch carnival-fetch feed-mirror valve-mmr-pilot gh-feed-ping; do
        install -m 644 "$APP/server/$job.service" "$APP/server/$job.timer" /etc/systemd/system/
    done
else
    if [[ ! -r "$ENV_FILE" ]]; then
        echo "Missing $ENV_FILE. Run setup.sh --stage first." >&2
        exit 1
    fi
    for unit in "$APP"/server/*.{service,timer}; do
        if ! cmp -s "$unit" "/etc/systemd/system/${unit##*/}"; then
            echo "Unit $unit is not staged. Run setup.sh --stage first." >&2
            exit 1
        fi
    done
fi
if telegram_configured && ! telegram_ready; then
    echo "Telegram support is missing. Run setup.sh --stage with Telegram configured." >&2
    exit 1
fi
systemctl daemon-reload
if [[ "$mode" == --stage ]]; then
    echo "Staged. Check the changed services and public files, then run bash $APP/server/setup.sh --activate"
    exit 0
fi

systemctl enable --now feed-mirror.timer
if configured STRATZ_TOKEN; then
    systemctl enable --now protracker-fetch.timer
else
    pause_timer protracker-fetch.timer
    echo "Skill builds paused. Set STRATZ_TOKEN in $ENV_FILE."
fi
if telegram_configured; then
    systemctl enable --now carnival-fetch.timer
else
    pause_timer carnival-fetch.timer
    echo "Carnival paused. Set TG_API_ID, TG_API_HASH and TG_SESSION in $ENV_FILE."
fi
if configured GH_FEED_TOKEN; then
    systemctl enable --now gh-feed-ping.timer
else
    pause_timer gh-feed-ping.timer
    echo "GitHub dispatch paused. Set GH_FEED_TOKEN in $ENV_FILE."
fi
if configured STEAM_API_KEY; then
    systemctl enable valve-collect
    systemctl restart valve-collect
    systemctl enable --now valve-serve valve-export.timer valve-draft-weekly.timer valve-mmr-pilot.timer
    echo "Check progress with journalctl -u valve-collect -n 20 --no-pager"
else
    pause_timer valve-mmr-pilot.timer
    echo "Set STEAM_API_KEY in $ENV_FILE and rerun setup to start the Valve collector."
fi
if [[ "$mode" != --activate ]]; then
    systemctl enable launch-count
    systemctl restart launch-count
fi
