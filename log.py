#!/usr/bin/env python3
"""
log.py - paper-trade the board. No money, no decisions, just a record.

Writes plain CSV so it diffs cleanly in git and opens in any spreadsheet:

    data/picks.csv    every play the board surfaced, at the moment it did
    data/results.csv  the actual stat, once the game has finished

Uses the SAME engine as the live board (edge.py): Pinnacle/Circa two-sided
devigged, line-matched, longshots banded off. What gets logged is exactly
what the page showed.

    python3 log.py scan            # append today's plays
    python3 log.py settle          # grade the finished ones
    python3 log.py report          # predicted vs actual -- the only number that matters
    python3 log.py daily           # all three, for cron or CI
"""

import argparse
import csv
import importlib.util
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).parent
DATA = HERE / "data"
PICKS = DATA / "picks.csv"
RESULTS = DATA / "results.csv"

PICK_COLS = ["logged_at","event_id","odd_id","league","matchup","player","market",
             "side","line","venue","price","fair_prob","ev","mine","stake","ref"]
RESULT_COLS = ["event_id","odd_id","venue","settled_at","actual","outcome"]


def load_edge():
    spec = importlib.util.spec_from_file_location("edge", HERE / "edge.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def read_csv(path, cols):
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def append_csv(path, cols, rows):
    DATA.mkdir(exist_ok=True)
    new = not path.exists()
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        if new:
            w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in cols})


def pick_key(r):
    """One play = one bet at one venue at one price. A new price is a new play."""
    return (r.get("event_id"), r.get("odd_id"), r.get("venue"), str(r.get("price")))


# ----------------------------------------------------------------------- scan

def cmd_scan(args):
    E = load_edge()
    key = E.read_key(args.key)

    leagues = ([l.strip().upper() for l in args.leagues.split(",")] if args.leagues
               else None)
    if leagues is None:
        leagues = E.discover(key)
    print(f"scanning {len(leagues)} leagues")

    existing = {pick_key(r) for r in read_csv(PICKS, PICK_COLS)}
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    fresh, scanned = [], 0

    for lg in leagues:
        try:
            payload = E.api(key, leagueID=lg, oddsAvailable="true",
                            limit=str(args.max_events))
        except RuntimeError as e:
            print(f"  {lg}: {e}", file=sys.stderr)
            continue
        if not (payload.get("data") or []):
            continue
        n = 0
        for r in E.find_edges(payload, ["all"], args.min_ev/100.0,
                              args.max_ev/100.0, args.max_stale,
                              None, True, 0.25, 0.75):
            scanned += 1
            row = {"logged_at": now, "event_id": r["event_id"], "odd_id": r["odd_id"],
                   "league": lg, "matchup": r.get("matchup",""), "player": r["player"],
                   "market": r["market"], "side": r["side"],
                   "line": "" if r["line"] is None else r["line"],
                   "venue": r["venue"], "price": r["price"],
                   "fair_prob": round(r["fair_p"], 5), "ev": round(r["ev"], 5),
                   "mine": 1 if r.get("mine") else 0, "stake": args.stake,
                   "ref": r.get("ref", "")}
            if pick_key(row) not in existing:
                existing.add(pick_key(row))
                fresh.append(row)
                n += 1
        if n:
            print(f"  {lg:<24} {n} new")
        time.sleep(args.sleep)

    append_csv(PICKS, PICK_COLS, fresh)
    print(f"\n{len(fresh)} new plays logged ({scanned} seen, rest already on file)")
    print(f"total on file: {len(existing)}")
    return 0


# --------------------------------------------------------------------- settle

def find_stat(ev, player_id, stat_id):
    res = ev.get("results") or {}
    for box in (res.get("game"), res, res.get("players")):
        if not isinstance(box, dict):
            continue
        blk = box.get(player_id)
        if isinstance(blk, dict):
            for k in (stat_id, stat_id.replace("_",""), stat_id.lower()):
                if k in blk:
                    try: return float(blk[k])
                    except (TypeError, ValueError): pass
            inner = blk.get("game") or blk.get("full")
            if isinstance(inner, dict) and stat_id in inner:
                try: return float(inner[stat_id])
                except (TypeError, ValueError): pass
    return None


def cmd_settle(args):
    E = load_edge()
    key = E.read_key(args.key)
    picks = read_csv(PICKS, PICK_COLS)
    done = {(r["event_id"], r["odd_id"], r["venue"]) for r in read_csv(RESULTS, RESULT_COLS)}
    open_picks = [r for r in picks if (r["event_id"], r["odd_id"], r["venue"]) not in done]
    if not open_picks:
        print("nothing open to settle")
        return 0

    by_event = {}
    for r in open_picks:
        by_event.setdefault(r["event_id"], []).append(r)
    print(f"{len(open_picks)} open across {len(by_event)} events")

    out, unresolved = [], 0
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for eid, rows in list(by_event.items())[:args.max_events_settle]:
        try:
            payload = E.api(key, eventID=eid)
        except RuntimeError:
            continue
        evs = payload.get("data") or []
        if not evs:
            continue
        ev = evs[0]
        st = ev.get("status") or {}
        if not (st.get("completed") or st.get("ended")
                or str(st.get("displayShort","")).lower() in ("final","ft")):
            continue
        odds = ev.get("odds") or {}
        for r in rows:
            odd = odds.get(r["odd_id"]) or {}
            actual = None
            if odd.get("score") is not None:
                try: actual = float(odd["score"])
                except (TypeError, ValueError): actual = None
            if actual is None:
                actual = find_stat(ev, odd.get("playerID"), r["market"])
            if actual is None:
                unresolved += 1
                continue
            if r["line"] in ("", None):
                # A yes/no prop carries no line: "to record a touchdown" is
                # won by doing it once, so the threshold is a half.
                if "-yn-" not in str(r["odd_id"]):
                    unresolved += 1
                    continue
                line = 0.5
            else:
                line = float(r["line"])
            if actual == line:
                outcome = "push"
            else:
                won = (actual > line) == str(r["side"]).lower().startswith(("over","yes"))
                outcome = "win" if won else "loss"
            out.append({"event_id": eid, "odd_id": r["odd_id"], "venue": r["venue"],
                        "settled_at": now, "actual": actual, "outcome": outcome})
        time.sleep(args.sleep)

    append_csv(RESULTS, RESULT_COLS, out)
    print(f"settled {len(out)}; {unresolved} finished but stat not found")
    return 0


# --------------------------------------------------------------------- report

def profit(price):
    o = float(str(price).replace("+",""))
    return 100.0/abs(o) if o < 0 else o/100.0


def cmd_report(args):
    # One bet can be logged several times at different prices, and each is a
    # separate play. Keying on event+odd+venue alone silently threw the
    # cheaper ones away -- 172 of 1,272 at the time this was found.
    picks = read_csv(PICKS, PICK_COLS)
    by_leg = {}
    for r in picks:
        by_leg.setdefault((r["event_id"], r["odd_id"], r["venue"]), []).append(r)
    results = read_csv(RESULTS, RESULT_COLS)
    graded = []
    for res in results:
        # The result is the same stat whatever price you got it at, so it
        # grades every play on that leg.
        for p in by_leg.get((res["event_id"], res["odd_id"], res["venue"]), []):
            graded.append((p, res))

    print("=" * 60)
    print(f"  PAPER RECORD   {len(picks)} logged   {len(graded)} settled")
    print("=" * 60)
    if not graded:
        print("\nNothing settled yet. Run `settle` after games finish.")
        return 0

    w = sum(1 for _, r in graded if r["outcome"] == "win")
    l = sum(1 for _, r in graded if r["outcome"] == "loss")
    staked = pnl = predicted = 0.0
    for p, r in graded:
        s = float(p["stake"])
        staked += s
        predicted += float(p["ev"]) * s
        if r["outcome"] == "win":
            pnl += s * profit(p["price"])
        elif r["outcome"] == "loss":
            pnl -= s

    print(f"\n  record        {w}-{l}" + (f"   hit rate {w/(w+l)*100:.1f}%" if w+l else ""))
    print(f"  staked        ${staked:,.2f}")
    print(f"  paper P&L     {pnl:+,.2f}" + (f"   ROI {pnl/staked*100:+.1f}%" if staked else ""))
    print(f"\n  THE MODEL PREDICTED   {predicted:+,.2f}")
    print(f"  YOU ACTUALLY GOT      {pnl:+,.2f}")
    gap = pnl - predicted
    print(f"  GAP                   {gap:+,.2f}")

    if len(graded) < 200:
        print(f"\n  {len(graded)}/200 settled. Too early to judge -- read it as a hint.")
    else:
        if gap > -staked * 0.03:
            print("\n  VERDICT: the model is tracking reality. The edge looks real.")
        elif gap > -staked * 0.10:
            print("\n  VERDICT: running behind prediction. Raise the EV threshold.")
        else:
            print("\n  VERDICT: the model is WRONG. The fair prices are not fair.")
            print("  Do not bet this. Something upstream is broken.")

    def ref_class(p):
        ref = str(p.get("ref") or "")
        if "2-sided" in ref:
            return "2-sided devig (clean)"
        if "VIG INCLUDED" in ref:
            return "1-sided, vig included (suspect)"
        if "1-sided" in ref:
            return "1-sided, consensus devig"
        return "unrecorded"

    for label, keyf in (("BY LEAGUE", lambda p: p["league"]),
                        ("BY VENUE", lambda p: p["venue"]),
                        ("BY SIDE", lambda p: p["side"]),
                        ("BY REFERENCE", ref_class)):
        agg = {}
        for p, r in graded:
            k = keyf(p)
            d = agg.setdefault(k, [0, 0, 0.0])
            d[0] += r["outcome"] == "win"
            d[1] += r["outcome"] in ("win", "loss")
            s = float(p["stake"])
            d[2] += s * profit(p["price"]) if r["outcome"] == "win" else (
                -s if r["outcome"] == "loss" else 0)
        print(f"\n  {label}")
        for k, (kw, kn, kp) in sorted(agg.items(), key=lambda kv: -kv[1][1])[:12]:
            rate = f"{kw/kn*100:5.1f}%" if kn else "    -"
            print(f"    {str(k)[:24]:<24} {kw:>4}/{kn:<5} {rate} {kp:>+9.2f}")
    return 0


def cmd_daily(args):
    print(f"\n### {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M')} UTC ###\n")
    cmd_scan(args); print()
    cmd_settle(args); print()
    cmd_report(args)
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__,
            formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["scan","settle","report","daily"])
    ap.add_argument("--leagues", help="default: every league your key has")
    ap.add_argument("--min-ev", type=float, default=2.0)
    ap.add_argument("--max-ev", type=float, default=15.0)
    ap.add_argument("--max-stale", type=float, default=45.0)
    ap.add_argument("--max-events", type=int, default=12)
    ap.add_argument("--max-events-settle", type=int, default=40)
    ap.add_argument("--stake", type=float, default=10.0)
    ap.add_argument("--sleep", type=float, default=1.2)
    ap.add_argument("--key")
    a = ap.parse_args()
    return {"scan":cmd_scan,"settle":cmd_settle,"report":cmd_report,"daily":cmd_daily}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main() or 0)
