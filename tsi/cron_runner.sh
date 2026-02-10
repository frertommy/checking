#!/bin/bash
# TSI Daily Cron Runner
# Schedule: 0 6 * * * /path/to/tsi/cron_runner.sh
#
# Runs the TSI pipeline daily at 06:00 UTC.
# Fetches latest ClubElo data, computes T0+T1, writes CSV + JSON.
#
# Setup:
#   chmod +x cron_runner.sh
#   crontab -e
#   0 6 * * * cd /path/to/project && ./tsi/cron_runner.sh >> tsi/logs/cron.log 2>&1

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
LOG_DIR="$SCRIPT_DIR/logs"

mkdir -p "$LOG_DIR"

echo "===== TSI Pipeline Run: $(date -u '+%Y-%m-%d %H:%M:%S UTC') ====="

cd "$PROJECT_DIR"

# Run the pipeline
python3 tsi/pipeline.py --days 60 --mock-news

echo "===== Complete: $(date -u '+%Y-%m-%d %H:%M:%S UTC') ====="
