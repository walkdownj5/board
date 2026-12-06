#!/usr/bin/env bash
# Daily: yesterday's corrected box scores, positions, red zone, projections.
set -uo pipefail
cd /opt/board
git fetch --depth=20 origin main -q && git reset --hard origin/main -q

python3 stats.py update --leagues NBA,NFL,NHL,NCAAF,NCAAB --days 4 || echo "update failed"
python3 stats.py positions --leagues NBA,NFL,NHL,NCAAF,NCAAB       || echo "positions failed"
python3 nflrz.py build --seasons 2025,2026                          || echo "red zone failed"
python3 project.py build --seasons 2025,2026                        || echo "projections failed"
