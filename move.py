#!/usr/bin/env python3
"""
move.py - catch the window: the sharp book moved, a soft book hasn't yet.

A static price gap might be a week old and there for a reason. A gap that
opened in the last twenty minutes, because Pinnacle repriced and nobody
else has caught up, is a different animal. This finds the second kind.

Keeps one small state file of the last snapshot, compares the next one to
it, and reports markets where:

  * the sharp reference moved by at least --ref-move points, and
  * a book you can bet barely moved at all, and
  * the resulting price is now in your favour.

    python3 move.py scan                # snapshot, compare, report
    python3 move.py scan --mine         # only Texas-legal venues
    python3 move.py report              # recent windows, no API calls

Standard library only. Writes data/state.csv and data/moves.csv.
"""

import argparse
import csv
import importlib.util
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).parent
DATA = HERE / "data"
STATE = DATA / "state.csv"
MOVES = DATA / "moves.csv"

STATE_COLS = ["key", "fair", "book", "price", "line", "ts"]
MOVE_COLS = ["found_at", "kind", "league", "matchup", "player", "market", "side", "line",
             "book", "price_then", "price_now", "fair_then", "fair_now",
             "ref_move_pts", "book_move_pts", "ev_now", "mine"]

# A market only counts as newly opened if we were actually watching. After a
# gap everything looks new, and calling that an opener would be a lie.
OPENER_MAX_GAP_MIN = 6.0


def load_edge():
    s = importlib.util.spec_from_file_location("edge", HERE / "edge.py")
    m = importlib.util.module_from_spec(s)
    s.loader.exec_module(m)
    return m


def read_csv(p, cols):
    if not p.exists():
        return []
    with open(p, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def write_csv(p, cols, rows):
    DATA.mkdir(exist_ok=True)
    with open(p, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in cols})


def append_csv(p, cols, rows):
    DATA.mkdir(exist_ok=True)
    new = not p.exists()
    with open(p, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        if new:
            w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in cols})


def snapshot_payload(E, payload, league, venues):
    """Current fair price and every bettable price, for markets Pinnacle prices."""
    out = {}
    for ev in (payload.get("data") or []):
        if not isinstance(ev, dict):
            continue
        names = {pid: (p.get("name") or (p.get("names") or {}).get("display"))
                 for pid, p in (ev.get("players") or {}).items() if isinstance(p, dict)}
        teams = ev.get("teams") or {}
        mu = (f"{(teams.get('away') or {}).get('names',{}).get('short','')}"
              f" @ {(teams.get('home') or {}).get('names',{}).get('short','')}")
        odds = ev.get("odds") or {}
        for oid, odd in odds.items():
            if not isinstance(odd, dict):
                continue
            kind = E.classify(oid, odd)
            if kind is None:
                continue
            if odd.get("cancelled") or odd.get("started"):
                continue
            books = odd.get("byBookmaker") or {}
            if not isinstance(books, dict):
                continue

            for bk, b in books.items():
                if bk in E.NEVER_TARGET or bk in E.REFERENCES or bk in E.DFS_PLACEHOLDER:
                    continue
                if venues != ["all"] and bk not in venues:
                    continue
                if not isinstance(b, dict) or b.get("available") is False or not b.get("odds"):
                    continue
                bl = E._f(b.get("overUnder") or b.get("spread"))

                # Same reference as the board: the median of every other
                # book at this line, falling back to the sharp book when
                # too few of them price it.
                peers = sorted(pp for ob, pp in
                               E._two_sided(odds, oid, bl, odd).items() if ob != bk)
                if len(peers) >= E.MIN_CONSENSUS_BOOKS:
                    fair = peers[len(peers) // 2]
                else:
                    fair = None
                    for ref in E.REFERENCES:
                        rb = books.get(ref)
                        if not isinstance(rb, dict) or not rb.get("odds"):
                            continue
                        opp = odds.get(odd.get("opposingOddID") or "")
                        orb = ((opp.get("byBookmaker") or {}).get(ref)
                               if isinstance(opp, dict) else None)
                        if isinstance(orb, dict) and orb.get("odds"):
                            fair = E.devig_pair(rb["odds"], orb["odds"])
                        break
                if fair is None:
                    continue
                try:
                    ev_now = fair * E.profit_per_unit(b["odds"]) - (1.0 - fair)
                except (ValueError, TypeError, ZeroDivisionError):
                    continue

                out[f"{ev.get('eventID')}|{oid}|{bk}"] = {
                    "fair": fair, "price": str(b["odds"]), "line": bl,
                    "book": bk, "league": league, "matchup": mu, "ev": ev_now,
                    "player": (names.get(odd.get("playerID"))
                               or odd.get("playerID")
                               or E._side_name(teams, odd, mu)),
                    "market": odd.get("statID", "?"), "side": odd.get("sideID", ""),
                    "mine": 1 if bk in E.MINE else 0,
                }
    return out


def cmd_scan(args, quiet=False):
    E = load_edge()
    key = E.read_key(args.key)
    venues = E.TX_VENUES if args.mine else ["all"]

    leagues = ([l.strip().upper() for l in args.leagues.split(",")] if args.leagues
               else None)
    if leagues is None:
        leagues = E.discover(key)

    now = datetime.now(timezone.utc)
    current = {}
    for lg in leagues:
        try:
            payload = E.api(key, leagueID=lg, oddsAvailable="true",
                            limit=str(args.max_events))
        except RuntimeError as e:
            print(f"  {lg}: {e}", file=sys.stderr)
            continue
        if payload.get("data"):
            current.update(snapshot_payload(E, payload, lg, venues))
        time.sleep(args.sleep)
    if not quiet:
        print(f"snapshot: {len(current):,} priced markets across {len(leagues)} leagues")

    prev_rows = read_csv(STATE, STATE_COLS)
    prev = {r["key"]: r for r in prev_rows}
    prev_ts = prev_rows[0]["ts"] if prev_rows else None

    # How long since the last snapshot. If we have been away, "new to us"
    # does not mean "new to the market".
    gap = None
    if prev_ts:
        try:
            gap = (now - datetime.fromisoformat(
                str(prev_ts).replace("Z", "+00:00"))).total_seconds() / 60
        except (ValueError, TypeError):
            gap = None
    watching = gap is not None and gap <= OPENER_MAX_GAP_MIN

    windows = []
    if prev:
        for k, c in current.items():
            p = prev.get(k)
            if not p:
                # A price that was not there a minute ago. An opening number
                # is the softest one a market ever has: nobody has bet it
                # into shape yet. The old code skipped these entirely, which
                # threw away the thing worth being fast for.
                if watching and c.get("ev", 0) >= args.min_ev / 100.0:
                    windows.append(dict(
                        found_at=now.isoformat(timespec="seconds"),
                        kind="opener", league=c.get("league", ""),
                        matchup=c.get("matchup", ""), player=c.get("player", ""),
                        market=c.get("market", ""), side=c.get("side", ""),
                        line=c.get("line", ""), book=c.get("book", ""),
                        price_then="", price_now=c.get("price", ""),
                        fair_then="", fair_now=round(c.get("fair", 0), 5),
                        ref_move_pts="", book_move_pts="",
                        ev_now=round(c.get("ev", 0), 5),
                        mine=1 if c.get("mine") else 0))
                continue
            try:
                fair_then, fair_now = float(p["fair"]), c["fair"]
                px_then, px_now = str(p["price"]), c["price"]
            except (ValueError, TypeError, KeyError):
                continue

            ref_move = (fair_now - fair_then) * 100          # points of probability
            book_move = (E.implied(px_now) - E.implied(px_then)) * 100

            # the sharp number moved, this book barely did
            if abs(ref_move) < args.ref_move or abs(book_move) > args.book_move:
                continue
            # and the lag now leaves you on the right side of it
            ev_now = fair_now * E.profit_per_unit(px_now) - (1 - fair_now)
            if not (args.min_ev/100.0 <= ev_now <= args.max_ev/100.0):
                continue

            windows.append({
                "found_at": now.isoformat(timespec="seconds"),
                "kind": "window",
                "league": c["league"], "matchup": c["matchup"], "player": c["player"],
                "market": c["market"], "side": c["side"],
                "line": "" if c["line"] is None else c["line"],
                "book": c["book"], "price_then": px_then, "price_now": px_now,
                "fair_then": round(fair_then,4), "fair_now": round(fair_now,4),
                "ref_move_pts": round(ref_move,2), "book_move_pts": round(book_move,2),
                "ev_now": round(ev_now,4), "mine": c["mine"],
            })

    write_csv(STATE, STATE_COLS,
              [{"key": k, "fair": round(v["fair"],5), "book": v["book"],
                "price": v["price"], "line": "" if v["line"] is None else v["line"],
                "ts": now.isoformat(timespec="seconds")} for k, v in current.items()])

    if not prev:
        if not quiet:
            print("\nFirst snapshot stored. Run again and it starts finding windows.")
        return 0

    # Openers carry no movement to sort on, and they are the ones worth
    # seeing first anyway.
    windows.sort(key=lambda w: (0 if w.get("kind") == "opener" else 1,
                                -abs(w["ref_move_pts"] or 0)
                                if w.get("ref_move_pts") not in ("", None) else 0))
    append_csv(MOVES, MOVE_COLS, windows)
    if not quiet:
        show(windows, prev_ts, now, args.stake)
    elif windows:
        for w in windows[:6]:
            tag = "OPEN " if w.get("kind") == "opener" else "window"
            print(f"  {tag} {w['league']:5s} {str(w['player'])[:20]:20s} "
                  f"{w['market'][:14]:14s} {w['side']:5s} {w['price_now']:>6s} "
                  f"@ {w['book'][:12]:12s} EV {float(w['ev_now'])*100:+.1f}%")
    return len(windows)


def _push(args):
    """Hand off to notify.py. Never allowed to break the watch loop."""
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "notify", Path(__file__).parent / "notify.py")
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        sys.argv = ["notify", "send", "--min-ev", str(args.push_min_ev)]
        if args.push_mine_only:
            sys.argv.append("--mine-only")
        m.main()
    except SystemExit:
        pass
    except Exception as e:
        print(f"  push: {type(e).__name__}: {e}", file=sys.stderr)


def cmd_watch(args):
    """Poll in one process instead of once per scheduled run.

    A scheduled job on a shared runner lands ten to thirty minutes late, and
    an opening number is gone in one. Holding the loop open for the hour and
    polling every minute turns a half-hour blind spot into a sixty-second
    one, which is the difference between seeing a soft price and reading
    about it afterwards."""
    # On a CI runner the job has to end; on a box of your own it should not.
    # --minutes 0 means keep going.
    forever = args.minutes <= 0
    deadline = float("inf") if forever else time.time() + args.minutes * 60
    rounds = 0
    found = 0
    while time.time() < deadline:
        start = time.time()
        rounds += 1
        try:
            n = cmd_scan(args, quiet=True)
            found += n
            # Push inside the loop, not at the end of the job. A window that
            # lives ten minutes is no use announced fifty minutes later.
            if n and args.push:
                _push(args)
        except Exception as e:
            print(f"  round {rounds}: {type(e).__name__}: {e}", file=sys.stderr)
        left = deadline - time.time()
        if left <= 0:
            break
        nap = max(5.0, args.every - (time.time() - start))
        if not forever and nap > left:
            break
        time.sleep(nap)
        if forever and rounds % 40 == 0:
            print(f"  ... {rounds} rounds, {found} found so far", flush=True)
    span = "continuously" if forever else f"over {args.minutes:g} min"
    print(f"watched {rounds} rounds {span}, {found} found")
    return 0


def show(windows, prev_ts, now, stake):
    gap = ""
    if prev_ts:
        try:
            mins = (now - datetime.fromisoformat(prev_ts)).total_seconds()/60
            gap = f" in the last {mins:.0f} minutes"
        except (ValueError, TypeError):
            pass
    print(f"\n{'='*66}\n  {len(windows)} windows opened{gap}\n{'='*66}")
    if not windows:
        print("\nNo sharp moves with a lagging book. Normal between quiet scans.")
        return
    for w in windows[:25]:
        star = "*" if w["mine"] else " "
        ln = f" {w['line']}" if w["line"] != "" else ""
        arrow = "steamed UP" if w["ref_move_pts"] > 0 else "dropped"
        print(f"\n  {w['ev_now']*100:+5.1f}% {star} {w['book'].upper():<16} "
              f"{w['player']} {w['side']}{ln} {w['market'].replace('_',' ')}")
        print(f"          Pinnacle {arrow} {abs(w['ref_move_pts']):.1f} pts "
              f"({float(w['fair_then'])*100:.1f}% -> {float(w['fair_now'])*100:.1f}%)")
        print(f"          {w['book']} still at {w['price_now']}"
              f" (was {w['price_then']}, moved {abs(w['book_move_pts']):.1f})")
        print(f"          stake ${stake:,.0f}   [{w['matchup']}]")
    if len(windows) > 25:
        print(f"\n  ... and {len(windows)-25} more in data/moves.csv")
    print("\nThese are FRESH. A lagging book usually catches up fast -- or the")
    print("move was news you don't know about yet. Check the player's status.")


def cmd_report(args):
    rows = read_csv(MOVES, MOVE_COLS)
    if not rows:
        print("no windows recorded yet")
        return 0
    print(f"{len(rows)} windows recorded\n")
    from collections import Counter
    for label, f in (("by book", lambda r: r["book"]),
                     ("by league", lambda r: r["league"]),
                     ("by market", lambda r: r["market"])):
        c = Counter(f(r) for r in rows)
        print(f"  {label}: " + ", ".join(f"{k} {v}" for k, v in c.most_common(8)))
    big = sorted(rows, key=lambda r: -abs(float(r["ref_move_pts"] or 0)))[:10]
    print("\n  biggest sharp moves caught:")
    for r in big:
        print(f"    {float(r['ref_move_pts']):+6.1f} pts  {r['book']:<16} "
              f"{r['player']} {r['side']} {r['market']}")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__,
            formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["scan", "watch", "report"])
    ap.add_argument("--leagues")
    ap.add_argument("--mine", action="store_true")
    ap.add_argument("--ref-move", type=float, default=1.5,
                    help="minimum sharp move, in points of probability (default 1.5)")
    ap.add_argument("--book-move", type=float, default=0.6,
                    help="how little the soft book may have moved (default 0.6)")
    ap.add_argument("--min-ev", type=float, default=2.0)
    ap.add_argument("--max-ev", type=float, default=15.0)
    ap.add_argument("--max-events", type=int, default=12)
    ap.add_argument("--stake", type=float, default=10.0)
    ap.add_argument("--sleep", type=float, default=1.2)
    ap.add_argument("--key")
    ap.add_argument("--minutes", type=float, default=50,
                    help="how long `watch` keeps polling (default 50)")
    ap.add_argument("--every", type=float, default=75,
                    help="seconds between polls while watching (default 75)")
    ap.add_argument("--push", action="store_true",
                    help="push findings to your phone as they are found")
    ap.add_argument("--push-min-ev", type=float, default=3.0)
    ap.add_argument("--push-mine-only", action="store_true")
    a = ap.parse_args()
    if a.cmd == "watch":
        return cmd_watch(a)
    # cmd_scan returns how many it found, which the watcher wants and the
    # shell must not see: finding 72 windows is not exit code 72.
    out = {"scan": cmd_scan, "report": cmd_report}[a.cmd](a)
    return 0 if a.cmd == "scan" else out


if __name__ == "__main__":
    sys.exit(main() or 0)
