#!/usr/bin/env python3
"""
notify.py -- push what the watcher finds, while it is still there.

The watcher spots a soft number inside a minute and then it sits in a CSV
until someone opens the page. For a window that lives ten minutes that is
the same as not having found it.

This pushes. Two routes, both free and neither needing anything run on your
own machine:

  ntfy   set the NTFY_TOPIC secret to a long random string, install the
         ntfy app, subscribe to that topic. No account. Anyone who guesses
         the topic can read it, so make it long and do not publish it.
  hook   set WEBHOOK_URL to a Discord or Slack incoming webhook. Useful if
         you want the plays landing in the channel you post them to anyway.

Set either, both, or neither -- with neither it does nothing and says so.

    notify.py send                  anything new since the last send
    notify.py test                  prove the wiring works
"""

import argparse
import csv
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).parent
MOVES = HERE / "data" / "moves.csv"
MARK = HERE / "data" / "notified.txt"

NTFY = "https://ntfy.sh/"
MAX_PER_PUSH = 8          # a phone buzzing forty times is a phone on silent


def _post(url, body, headers, timeout=20):
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status
    except urllib.error.HTTPError as e:
        print(f"  push failed: HTTP {e.code}", file=sys.stderr)
    except urllib.error.URLError as e:
        print(f"  push failed: {e.reason}", file=sys.stderr)
    return None


def send_ntfy(topic, title, lines, tag="moneybag"):
    return _post(NTFY + topic.strip("/"),
                 "\n".join(lines).encode("utf-8"),
                 {"Title": title, "Tags": tag, "Priority": "default",
                  "Content-Type": "text/plain; charset=utf-8"})


def send_hook(url, title, lines):
    text = f"**{title}**\n" + "\n".join(lines)
    # Discord wants `content`, Slack wants `text`. Sending both is harmless
    # and saves asking which one you used.
    payload = json.dumps({"content": text, "text": text}).encode("utf-8")
    return _post(url, payload, {"Content-Type": "application/json"})


def read_mark():
    if MARK.exists():
        return MARK.read_text().strip()
    return ""


def write_mark(ts):
    MARK.parent.mkdir(parents=True, exist_ok=True)
    MARK.write_text(ts)


def load_new(since, min_ev, mine_only):
    if not MOVES.exists():
        return []
    out = []
    with open(MOVES, newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            ts = r.get("found_at", "")
            if not ts or ts <= since:
                continue
            try:
                ev = float(r.get("ev_now") or 0)
            except ValueError:
                continue
            if ev * 100 < min_ev:
                continue
            if mine_only and str(r.get("mine")) != "1":
                continue
            out.append(r)
    # openers first, then the biggest edges
    out.sort(key=lambda r: (0 if r.get("kind") == "opener" else 1,
                            -float(r.get("ev_now") or 0)))
    return out


def describe(r):
    try:
        ev = float(r["ev_now"]) * 100
    except (ValueError, KeyError):
        ev = 0.0
    tag = "OPEN" if r.get("kind") == "opener" else "MOVE"
    line = f' {r["line"]}' if r.get("line") not in ("", None) else ""
    mine = " *" if str(r.get("mine")) == "1" else ""
    return (f'{tag} {r.get("league","")} {r.get("player","")} '
            f'{r.get("market","")} {r.get("side","")}{line} '
            f'{r.get("price_now","")} @ {r.get("book","")} '
            f'{ev:+.1f}%{mine}')


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["send", "test"])
    ap.add_argument("--min-ev", type=float, default=3.0,
                    help="only push edges at least this big (default 3)")
    ap.add_argument("--mine-only", action="store_true",
                    help="only books you can actually bet")
    a = ap.parse_args()

    topic = (os.environ.get("NTFY_TOPIC") or "").strip()
    hook = (os.environ.get("WEBHOOK_URL") or "").strip()
    if not (topic or hook):
        print("no NTFY_TOPIC and no WEBHOOK_URL set -- nothing to push to")
        return 0

    if a.cmd == "test":
        lines = ["If you are reading this on your phone, the wiring works.",
                 "Openers and line moves will arrive here from now on."]
        ok = []
        if topic:
            ok.append(("ntfy", send_ntfy(topic, "BeatTheBooks test", lines, "white_check_mark")))
        if hook:
            ok.append(("webhook", send_hook(hook, "BeatTheBooks test", lines)))
        for name, status in ok:
            print(f"  {name}: {'sent' if status else 'failed'}")
        return 0

    since = read_mark()
    rows = load_new(since, a.min_ev, a.mine_only)
    if not rows:
        print("nothing new worth pushing")
        return 0

    newest = max(r["found_at"] for r in rows)
    shown = rows[:MAX_PER_PUSH]
    extra = len(rows) - len(shown)
    lines = [describe(r) for r in shown]
    if extra > 0:
        lines.append(f"...and {extra} more on the board")
    opens = sum(1 for r in rows if r.get("kind") == "opener")
    title = (f"{len(rows)} new"
             + (f", {opens} just opened" if opens else "")
             + f" -- {datetime.now(timezone.utc).strftime('%H:%M')} UTC")

    sent = False
    if topic:
        sent = bool(send_ntfy(topic, title, lines)) or sent
    if hook:
        sent = bool(send_hook(hook, title, lines)) or sent
    # Only move the mark if something actually went out, so a failed push
    # is retried rather than silently swallowed.
    if sent:
        write_mark(newest)
        print(f"pushed {len(shown)} of {len(rows)}")
    else:
        print("push failed; mark not moved, will retry next round")
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
