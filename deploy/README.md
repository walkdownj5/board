# Running the board on your own box

GitHub's scheduler dropped most of our runs: the two-hourly scan fired
three times in a day, the daily log refresh never fired at all, and the
watcher never fired either. Nothing was being measured, which blocks every
question worth answering. A $5 box fixes that and lets the watcher run
continuously rather than in fifty-minute bursts.

## What you need

Any cheap Ubuntu 22.04 or 24.04 VPS — Hetzner, DigitalOcean, Vultr, Linode.
The smallest tier is plenty; this is a few MB of Python making HTTPS calls.

## Steps

1. **Make the box** and note its IP.

2. **SSH in as root** and fetch this directory:

   ```
   apt-get update && apt-get install -y git
   git clone --depth 1 https://github.com/walkdownj5/board /tmp/board
   bash /tmp/board/deploy/install.sh
   ```

3. **It will stop and print an SSH public key.** Add it at
   github.com/walkdownj5/board → Settings → Deploy keys → Add deploy key,
   and tick **Allow write access**. The box needs write access because it
   commits the picks and the rebuilt board.

4. **Run `bash /tmp/board/deploy/install.sh` again.** It will stop a second
   time having created `/etc/board.env`. Put your key in it:

   ```
   nano /etc/board.env
   ```

   `SGO_KEY` is required. `NTFY_TOPIC` is a long random string you also
   subscribe to in the ntfy app, for phone pushes. `WEBHOOK_URL` is a
   Discord or Slack webhook if you want the plays in a channel.

5. **Run it a third time.** It installs the services and starts them.

## Checking it

```
journalctl -u board-watch -f          # the watcher, live
systemctl list-timers 'board-*'       # when the rest next runs
systemctl status board-watch          # is it alive
```

## What runs

| unit | what | when |
|---|---|---|
| `board-watch` | continuous line watcher, pushes to your phone | always |
| `board-scan` | rebuild the board, paper log, settle, results page | every 30 min |
| `board-logs` | box scores, positions, red zone, projections | daily 11:23 UTC |
| `board-sync` | commit and push what accumulated | every 15 min |

The watcher polls every 20 seconds across five leagues at 25 events each:
about 22,500 objects an hour, 540,000 a day. Your Pro plan allows unlimited
objects a month, capped at 300,000 an hour and 3,000,000 a day, so that is
roughly 7% of the hourly allowance. Requests run at 15 a minute against a
limit of 300. Edit `--every` in
`/etc/systemd/system/board-watch.service` and
`systemctl daemon-reload && systemctl restart board-watch` to change it. The GitHub workflows can stay enabled as
a backstop — they are harmless when they do fire, and the sync job rebases
before pushing.

## Turning it off

```
systemctl disable --now board-watch board-scan.timer board-logs.timer board-sync.timer
```
