# Keeping time

The board's edge is speed. `log.py clv` says its plays beat the closing
line 73.8% of the time by an average of 1.10 points of probability -- that
is a statement about catching a price before the book fixes it, not about
predicting players. Every hour between a line going up and the scan seeing
it is edge given away.

GitHub's `schedule:` cron does not keep time. Measured on this repo,
22 December 2026, over the preceding three days:

| | |
|---|---|
| cron asks for | every 2.0 h (12/day) |
| median gap | 6.3 h |
| worst gap | 11.0 h |
| actual | **3.7 runs/day** |

Scheduled workflows are queued at low priority on free runners and dropped
under load. Nothing in the YAML fixes it.

## The fix

Trigger the workflow from a scheduler that does keep time. `scan.yml`
already accepts `workflow_dispatch`, so nothing about the scan, the secrets
or the board changes -- only what pokes it.

Two options, pick one:

- **`dispatch.sh`** -- cron on any box you already have. A $5 VPS, or the
  Linux terminal on a Chromebook if it is up when slates run. Setup is in
  the file's header.
- **`worker.js`** -- Cloudflare Worker, free tier, nothing to keep awake.
  Setup in the file's header.

Every 20 minutes is a reasonable starting cadence: 72 scans a day against
the 3.7 you get now. `scan.yml` declares a concurrency group, so a dispatch
arriving mid-run is collapsed rather than queued.

The `schedule:` block stays in `scan.yml` on purpose. It is a poor primary
trigger and a perfectly good backstop for the day the external scheduler
stops paying attention.

## Checking it worked

```
gh api "repos/walkdownj5/board/actions/runs?per_page=50" \
  --jq '[.workflow_runs[] | select(.name=="Scan and publish")][0:10][]
        | "\(.created_at)  \(.event)  \(.conclusion)"'
```

`event` should read `workflow_dispatch` on the recent ones. If the gaps
are still six hours, the scheduler is not firing -- check its own logs
before changing anything here.
