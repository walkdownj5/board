#!/usr/bin/env bash
# Fire the board's scan from a scheduler that actually keeps time.
#
# GitHub's `schedule:` cron is best-effort and heavily deprioritised on free
# runners. Measured on this repo over three days in December 2026: the cron
# asks for every 2 hours, the median gap was 6.3 hours and the worst was 11.
# 3.7 runs a day against 12 intended.
#
# That matters here more than it would elsewhere. The board's measured edge
# is catching a price before the book corrects it, so a scan that arrives six
# hours late is not finding a stale line -- the line has already moved. This
# script replaces the trigger and nothing else: the workflow, the secrets and
# the board all stay exactly where they are.
#
# Setup
#   1. Make a fine-grained GitHub token with Actions: read and write on
#      walkdownj5/board only. Nothing else.
#   2. Put it somewhere the cron user can read, chmod 600:
#        echo 'GH_DISPATCH_TOKEN=github_pat_...' > ~/.board-token
#   3. Add to crontab -e (every 20 minutes):
#        */20 * * * * . $HOME/.board-token && /path/to/dispatch.sh >> /tmp/board-cron.log 2>&1
#
# scan.yml already declares a concurrency group, so a dispatch landing while
# a run is in flight is collapsed rather than piling up.

set -euo pipefail

REPO="${BOARD_REPO:-walkdownj5/board}"
WORKFLOW="${BOARD_WORKFLOW:-scan.yml}"
REF="${BOARD_REF:-main}"
TOKEN="${GH_DISPATCH_TOKEN:-}"

if [ -z "$TOKEN" ]; then
  echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') no GH_DISPATCH_TOKEN in the environment" >&2
  exit 1
fi

code=$(curl -sS -o /tmp/board-dispatch.out -w '%{http_code}' \
  -X POST \
  -H "Accept: application/vnd.github+json" \
  -H "Authorization: Bearer ${TOKEN}" \
  -H "X-GitHub-Api-Version: 2022-11-28" \
  "https://api.github.com/repos/${REPO}/actions/workflows/${WORKFLOW}/dispatches" \
  -d "{\"ref\":\"${REF}\"}")

stamp=$(date -u '+%Y-%m-%dT%H:%M:%SZ')
if [ "$code" = "204" ]; then
  echo "$stamp dispatched ${WORKFLOW} on ${REF}"
else
  echo "$stamp dispatch failed HTTP ${code}: $(cat /tmp/board-dispatch.out)" >&2
  exit 1
fi
