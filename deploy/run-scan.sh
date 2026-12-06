#!/usr/bin/env bash
# Rebuild the board and keep the paper log. What scan.yml does, on a cron
# that actually fires.
set -uo pipefail
cd /opt/board
git fetch --depth=20 origin main -q && git reset --hard origin/main -q

python3 stats.py live --leagues NBA,NFL,NHL,NCAAF,NCAAB --hours 36 \
  || echo "live pull failed"
mkdir -p docs
# Same arguments the workflow uses, so the two produce the same board.
python3 render.py \
  --all-leagues \
  --max-events 12 \
  --out docs/index.html \
  --unit 10 \
  --top 250 || { echo "render failed"; exit 1; }
echo "" > docs/.nojekyll
python3 log.py scan   --stake 10 || echo "paper scan failed"
python3 log.py settle            || echo "settle failed"
python3 log.py report            || echo "report failed"
python3 log.py page --out docs/results.html || echo "results page failed"
