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
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).parent
DATA = HERE / "data"
PICKS = DATA / "picks.csv"
RESULTS = DATA / "results.csv"

# Must match the header already on disk, field for field. These last five
# were dropped from this list at some point while the header kept them, so
# every row written since was 20 fields against a 25-field header: 4,133 of
# them. csv.DictReader pads short rows with None instead of raising, so
# nothing ever failed -- the consensus price, the feed's fair price, the book
# count and both staleness ages simply stopped being recorded. They are the
# inputs the forward test needs, so they go back.
PICK_COLS = ["logged_at","event_id","odd_id","league","matchup","player","market",
             "side","line","venue","price","fair_prob","ev","mine","stake","ref",
             "fair_power","fair_shin","player_id","model_prob",
             "fair_consensus","fair_sgo","n_books","ref_age_min","venue_age_min"]
RESULT_COLS = ["event_id","odd_id","venue","settled_at","actual","outcome"]
CLOSING = DATA / "closing.csv"
CLOSING_COLS = ["event_id","odd_id","line","starts_at","captured_at",
                "close_fair","close_ref"]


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

_SIM = None


def _num(v, places=5):
    return "" if v is None else round(float(v), places)


def _model_prob(row, league=None):
    """Shadow only. Never gates a play -- see sim.py score for why."""
    global _SIM
    if _SIM is False:
        return ""
    if _SIM is None:
        try:
            spec = importlib.util.spec_from_file_location("sim", HERE / "sim.py")
            _SIM = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(_SIM)
        except Exception as e:
            print(f"  sim.py would not load: {type(e).__name__}: {e}",
                  file=sys.stderr)
            _SIM = False
            return ""
    try:
        ln = row.get("line")
        if ln in ("", None):
            ln = 0.5 if "-yn-" in str(row.get("odd_id")) else None
        if ln is None:
            return ""
        p = _SIM.model_prob(league or row.get("league") or "",
                            row.get("player_id", ""),
                            row.get("market", ""), float(ln),
                            row.get("side", "over"))
        if p is None and not getattr(_model_prob, "_said_none", False):
            _model_prob._said_none = True
            print(f"  model: no probability for {row.get('league')} "
                  f"{row.get('player_id')} {row.get('market')} {row.get('line')}",
                  file=sys.stderr)
        return "" if p is None else round(p, 5)
    except Exception as e:
        if not getattr(_model_prob, "_said", False):
            _model_prob._said = True
            print(f"  model unavailable: {type(e).__name__}: {e}",
                  file=sys.stderr)
        return ""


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
                              None, True, 0.25, 0.75,
                              markets=args.markets,
                              two_sided_only=args.two_sided_only):
            scanned += 1
            row = {"logged_at": now, "event_id": r["event_id"], "odd_id": r["odd_id"],
                   "league": lg, "matchup": r.get("matchup",""), "player": r["player"],
                   "market": r["market"], "side": r["side"],
                   "line": "" if r["line"] is None else r["line"],
                   "venue": r["venue"], "price": r["price"],
                   "fair_prob": round(r["fair_p"], 5), "ev": round(r["ev"], 5),
                   "mine": 1 if r.get("mine") else 0, "stake": args.stake,
                   "ref": r.get("ref", ""),
                   # Shadow prices. The board bets fair_prob; these are here
                   # so a forward test can score the methods on the same
                   # plays without re-fetching anything.
                   "fair_power": r.get("fair_power") if r.get("fair_power") is not None else "",
                   "fair_shin": r.get("fair_shin") if r.get("fair_shin") is not None else "",
                   "player_id": r.get("player_id", ""),
                   # The player's own distribution, logged before the game.
                   # Backtesting this needs a date cutoff or it reads the
                   # answer; logging it live cannot, which is the point.
                   "model_prob": _model_prob(r, lg),
                   "fair_consensus": _num(r.get("fair_consensus")),
                   "fair_sgo": _num(r.get("fair_sgo")),
                   "n_books": r.get("n_books", ""),
                   "ref_age_min": _num(r.get("ref_age_min"), 1),
                   "venue_age_min": _num(r.get("venue_age_min"), 1)}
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


def team_scores(ev):
    """(home, away) final score, however this event spells it."""
    res = (ev.get("results") or {}).get("game") or {}
    teams = ev.get("teams") or {}
    out = {}
    for side in ("home", "away"):
        v = None
        blob = res.get(side)
        if isinstance(blob, dict):
            v = blob.get("points")
        if v in (None, ""):
            v = (teams.get(side) or {}).get("score")
        try:
            out[side] = float(v)
        except (TypeError, ValueError):
            return None, None
    return out["home"], out["away"]


def settle_game_market(ev, pick):
    """Grade a moneyline, spread or total off the final score.

    The prop rule cannot do these. It asks whether a number beat a line and
    treats anything that is not "over" or "yes" as an under -- but a
    moneyline's sides are home and away, so every one of them was graded as
    an under on a line it does not have, and every spread was graded as
    "was the score below the handicap". Atlanta +6.5 was scored as a loss
    for having scored 12. One of twenty-three won."""
    bits = str(pick.get("odd_id") or "").split("-")
    if len(bits) < 2:
        return None
    bet, side = bits[-2].lower(), str(pick.get("side") or "").lower()
    home, away = team_scores(ev)
    if home is None:
        return None

    if bet == "ml":
        if side not in ("home", "away"):
            return None
        mine, theirs = (home, away) if side == "home" else (away, home)
        if mine == theirs:
            return ("push", mine)
        return ("win" if mine > theirs else "loss", mine)

    if bet == "sp":
        if side not in ("home", "away") or pick.get("line") in ("", None):
            return None
        try:
            spread = float(pick["line"])
        except ValueError:
            return None
        mine, theirs = (home, away) if side == "home" else (away, home)
        margin = mine + spread - theirs      # the handicap is on our side
        if abs(margin) < 1e-9:
            return ("push", margin)
        return ("win" if margin > 0 else "loss", margin)

    if bet == "ou":
        if pick.get("line") in ("", None):
            return None
        try:
            total_line = float(pick["line"])
        except ValueError:
            return None
        total = home + away
        if total == total_line:
            return ("push", total)
        over = total > total_line
        return ("win" if over == (side == "over") else "loss", total)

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

    # Newest first. This used to walk events in the order their picks were
    # logged and stop after --max-events-settle, so a backlog of old games
    # sat permanently in front of the queue: 83 events open, last night's
    # game 83rd, and every run spent its whole budget on stale NHL and
    # soccer from before the board was narrowed. New games never graded,
    # the paper record stopped growing, and CLV had nothing to join to.
    #
    # Events past --max-age-days are abandoned rather than retried forever.
    # An event that has not graded in three weeks is not going to.
    def _last_seen(rows):
        return max((r.get("logged_at") or "") for r in rows)

    cutoff = (datetime.now(timezone.utc)
              - timedelta(days=args.max_age_days)).isoformat()
    queue = [(eid, rows) for eid, rows in by_event.items()
             if _last_seen(rows) >= cutoff]
    stale = len(by_event) - len(queue)
    queue.sort(key=lambda kv: _last_seen(kv[1]), reverse=True)
    print(f"{len(open_picks)} open across {len(by_event)} events"
          + (f"; {stale} older than {args.max_age_days}d left alone" if stale else ""))

    out, unresolved = [], 0
    # A leg logged at three prices is still one leg with one outcome.
    # Appending a row per logged quote is what put 1,196 duplicate rows
    # into results.csv and let the page claim more settled plays than
    # it had ever logged.
    settled_legs = set()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for eid, rows in queue[:args.max_events_settle]:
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
            # Game markets are settled off the scoreboard, not off a stat
            # line. Do this before anything else: the prop path gets them
            # wrong rather than failing, which is how it went unnoticed.
            if str(r["odd_id"]).split("-")[1].lower() in ("all", "home", "away"):
                g = settle_game_market(ev, r)
                if g is None:
                    unresolved += 1
                    continue
                outcome, actual = g
                out.append({"event_id": eid, "odd_id": r["odd_id"],
                            "venue": r["venue"], "settled_at": now,
                            "actual": actual, "outcome": outcome})
                continue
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
            leg = (eid, r["odd_id"], r["venue"])
            if leg in settled_legs:
                continue
            settled_legs.add(leg)
            out.append({"event_id": eid, "odd_id": r["odd_id"], "venue": r["venue"],
                        "settled_at": now, "actual": actual, "outcome": outcome})
        time.sleep(args.sleep)

    append_csv(RESULTS, RESULT_COLS, out)
    print(f"settled {len(out)}; {unresolved} finished but stat not found")
    return 0


# ---------------------------------------------------------------------- close

def cmd_close(args):
    """Capture the closing fair price: the last two-sided sharp devig before
    kickoff.

    This is the fast read on whether an edge was real. ROI needs hundreds of
    settled bets to separate a signal from variance, because it carries the
    whole outcome distribution. CLV carries none of it: a play whose edge
    survives being re-priced against the closing sharp line was genuinely
    mispriced, and one whose edge evaporates was priced off a reference that
    was simply behind. You know which the moment the game starts, win or
    lose.

    Every run re-captures and overwrites, so the last capture before kickoff
    is the close. That is deliberate: a scheduled job on a shared runner
    lands ten to thirty minutes late, and a single shot at "30 minutes out"
    would miss it. Overwriting means lateness costs precision, not the
    reading.

    One request per league, not one per event. This runs every quarter hour
    and most of those runs find nothing in the window, so discovering that
    has to be cheap -- the league call carries startsAt and the odds
    together, so there is no second round trip.
    """
    E = load_edge()
    key = E.read_key(args.key)
    picks = read_csv(PICKS, PICK_COLS)
    settled = {(r["event_id"], r["odd_id"], r["venue"])
               for r in read_csv(RESULTS, RESULT_COLS)}
    have = {(r["event_id"], r["odd_id"]): r
            for r in read_csv(CLOSING, CLOSING_COLS)}

    by_event, leagues = {}, []
    for r in picks:
        if (r["event_id"], r["odd_id"], r["venue"]) in settled:
            continue
        by_event.setdefault(r["event_id"], []).append(r)
        if r["league"] and r["league"] not in leagues:
            leagues.append(r["league"])
    if not by_event:
        print("nothing open to price")
        return 0
    if args.leagues:
        leagues = [l.strip().upper() for l in args.leagues.split(",") if l.strip()]

    now = datetime.now(timezone.utc)
    stamp = now.isoformat(timespec="seconds")
    captured = in_window = 0
    for lg in leagues:
        try:
            payload = E.api(key, leagueID=lg, oddsAvailable="true",
                            limit=str(args.max_events))
        except RuntimeError as e:
            print(f"  {lg}: {e}", file=sys.stderr)
            continue
        for ev in (payload.get("data") or []):
            eid = ev.get("eventID")
            rows = by_event.get(eid)
            if not rows:
                continue
            st = ev.get("status") or {}
            if st.get("started") or st.get("ended") or st.get("completed"):
                continue
            starts = str(st.get("startsAt") or "")
            try:
                mins = (datetime.fromisoformat(starts.replace("Z", "+00:00"))
                        - now).total_seconds() / 60.0
            except (ValueError, TypeError):
                continue
            if not (0 <= mins <= args.before):
                continue
            in_window += 1
            odds = ev.get("odds") or {}
            seen = set()
            for r in rows:
                oid = r["odd_id"]
                if oid in seen:
                    continue
                seen.add(oid)
                line = None if r["line"] in ("", None) else float(r["line"])
                two = E._two_sided(odds, oid, line, odds.get(oid) or {})
                fair = ref = None
                for cand in E.REFERENCES:
                    if cand in two:
                        fair, ref = two[cand], f"{cand} (2-sided)"
                        break
                if fair is None:
                    continue
                have[(eid, oid)] = {"event_id": eid, "odd_id": oid,
                                    "line": r["line"], "starts_at": starts,
                                    "captured_at": stamp,
                                    "close_fair": round(fair, 5),
                                    "close_ref": ref}
                captured += 1
        time.sleep(args.sleep)

    DATA.mkdir(exist_ok=True)
    with open(CLOSING, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, CLOSING_COLS)
        w.writeheader()
        for row in have.values():
            w.writerow({c: row.get(c, "") for c in CLOSING_COLS})
    print(f"{in_window} event(s) inside {args.before:.0f} min of kickoff; "
          f"captured {captured} prices; {len(have)} on file")
    return 0


# --------------------------------------------------------------------- report

def profit(price):
    o = float(str(price).replace("+",""))
    return 100.0/abs(o) if o < 0 else o/100.0


def ref_class(p):
    ref = str(p.get("ref") or "")
    if "2-sided" in ref:
        return "2-sided devig (clean)"
    if "VIG INCLUDED" in ref:
        return "1-sided, vig included (suspect)"
    if "1-sided" in ref:
        return "1-sided, consensus devig"
    return "unrecorded"


def load_graded(per_price=False):
    """Every settled bet paired with its result, counted once each.

    Two things were double-counting. The result file can hold several rows
    for one leg, and this walked those rows, so a pick was graded once per
    duplicate -- which is how the page came to report more settled plays
    than it had ever logged.

    The one that mattered: the same bet is logged at every book quoting it,
    2.7 of them on average, and scoring each as its own play multiplied
    both the volume and the swing. You can only take one. So the record now
    keeps one row per distinct bet, at the best price among the books that
    had it, which is the bet you would actually have made. On the settled
    plays that is the difference between -2.5% and -4.3%, and between a
    sharp-priced slice that looks like +8.0% and one that is really +0.5%.

    per_price=True restores the old row-per-quote view.
    """
    picks = read_csv(PICKS, PICK_COLS)
    by_leg = {}
    for r in picks:
        by_leg.setdefault((r["event_id"], r["odd_id"], r["venue"]), []).append(r)

    # One result per leg. A duplicate is the same stat graded twice, and
    # where two disagree it is because the venue moved its line under the
    # same oddID -- the leg key cannot see the line, so take the first.
    result_of = {}
    for res in read_csv(RESULTS, RESULT_COLS):
        result_of.setdefault(
            (res["event_id"], res["odd_id"], res["venue"]), res)

    graded = []
    for leg, res in result_of.items():
        for p in by_leg.get(leg, []):
            graded.append((p, res))
    if per_price:
        return picks, graded

    best = {}
    for p, res in graded:
        k = (p["event_id"], p["odd_id"])
        if k not in best or profit(p["price"]) > profit(best[k][0]["price"]):
            best[k] = (p, res)
    return picks, list(best.values())


def tally(graded):
    """Wins, losses, stake, realised P&L and what the model said it would be."""
    t = dict(w=0, l=0, push=0, staked=0.0, pnl=0.0, predicted=0.0, n=len(graded))
    for p, r in graded:
        stake = float(p["stake"])
        t["staked"] += stake
        t["predicted"] += float(p["ev"]) * stake
        if r["outcome"] == "win":
            t["w"] += 1
            t["pnl"] += stake * profit(p["price"])
        elif r["outcome"] == "loss":
            t["l"] += 1
            t["pnl"] -= stake
        else:
            t["push"] += 1
    t["roi"] = (t["pnl"] / t["staked"] * 100) if t["staked"] else 0.0
    t["hit"] = (t["w"] / (t["w"] + t["l"]) * 100) if (t["w"] + t["l"]) else 0.0
    t["gap"] = t["pnl"] - t["predicted"]
    return t


RESULTS_CSS = """
:root{--bg:#0a0e14;--panel:#111722;--panel2:#161d2a;--rule:#1e2a38;
 --ink:#e8eef6;--slate:#93a4b8;--dim:#61748c;--lime:#44e08a;--rose:#ff7a7a;
 --amber:#ffc24b}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);
 font:15px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
.wrap{max-width:1000px;margin:0 auto;padding:18px 14px 60px}
a{color:var(--slate)}
h1{font:600 26px/1.2 "Barlow Condensed",sans-serif;letter-spacing:.01em;margin:0}
.sub{color:var(--dim);font-size:12px;margin-top:4px}
.sect{color:var(--dim);font-size:11px;text-transform:uppercase;
 letter-spacing:.09em;margin:26px 0 9px}
.num{font-variant-numeric:tabular-nums}
.kpi{display:grid;grid-template-columns:repeat(4,1fr);gap:9px}
.kpi .c{background:var(--panel);border:1px solid var(--rule);border-radius:9px;
 padding:11px 12px}
.kpi .k{color:var(--dim);font-size:10px;text-transform:uppercase;
 letter-spacing:.06em}
.kpi .v{font:600 23px/1.15 "Barlow Condensed",sans-serif;margin-top:3px}
.up{color:var(--lime)}.down{color:var(--rose)}.flat{color:var(--slate)}
.note{background:var(--panel);border:1px solid var(--rule);border-left:3px solid var(--amber);
 border-radius:7px;padding:10px 12px;color:var(--slate);font-size:13px;margin-top:12px}
table{width:100%;border-collapse:collapse;font-size:13px}
th{text-align:left;color:var(--dim);font-weight:500;font-size:10.5px;
 text-transform:uppercase;letter-spacing:.06em;padding:7px 8px;
 border-bottom:1px solid var(--rule);white-space:nowrap}
td{padding:7px 8px;border-bottom:1px solid rgba(30,42,56,.55);vertical-align:top}
tr:hover td{background:var(--panel)}
.r{text-align:right;white-space:nowrap}
.pill{display:inline-block;padding:1px 7px;border-radius:99px;font-size:10.5px;
 font-weight:600;letter-spacing:.02em}
.win{background:rgba(68,224,138,.14);color:#9bf0c4}
.loss{background:rgba(255,122,122,.13);color:#ffb3b3}
.pushp{background:rgba(147,164,184,.14);color:var(--slate)}
.mut{color:var(--dim)}
@media (max-width:640px){
  .kpi{grid-template-columns:repeat(2,1fr)}
  .hidesm{display:none}
}
"""


def _cls(v):
    return "up" if v > 0 else ("down" if v < 0 else "flat")


def cmd_page(args):
    """The paper record as a page, because a CSV in a repo is not a record
    you will ever actually look at."""
    import html as H
    picks, graded = load_graded(args.per_price)
    t = tally(graded)

    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location("render", HERE / "render.py")
        rnd = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(rnd)
    except Exception:
        rnd = None

    def bet_text(p):
        ln = None
        if p.get("line") not in ("", None):
            try:
                ln = float(p["line"])
            except ValueError:
                ln = None
        if rnd is not None:
            try:
                return rnd.say(p["player"], p["side"], ln, p["market"], p["league"])
            except Exception:
                pass
        return f'{p["side"]} {p.get("line","")} {p["market"]}'.strip()

    rows = []
    for p, r in graded:
        stake = float(p["stake"])
        if r["outcome"] == "win":
            net = stake * profit(p["price"])
        elif r["outcome"] == "loss":
            net = -stake
        else:
            net = 0.0
        rows.append((p, r, net))
    rows.sort(key=lambda x: x[1].get("settled_at", ""), reverse=True)

    out = []
    out.append("<!DOCTYPE html><html lang=en><head><meta charset=utf-8>")
    out.append('<meta name=viewport content="width=device-width,initial-scale=1">')
    out.append("<title>BeatTheBooks &mdash; paper record</title>")
    out.append('<link rel=preconnect href="https://fonts.googleapis.com">')
    out.append('<link href="https://fonts.googleapis.com/css2?'
               'family=Barlow+Condensed:wght@500;600&display=swap" rel=stylesheet>')
    out.append(f"<style>{RESULTS_CSS}</style></head><body><div class=wrap>")
    out.append('<h1>Paper record</h1>')
    mode = ("row per quote" if args.per_price
            else "one row per bet, at the best price")
    out.append(f'<div class=sub>{t["n"]} settled &middot; {mode} '
               f'&middot; flat ${int(float(picks[0]["stake"])) if picks else 10} units '
               f'&middot; {datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")} UTC '
               f'&middot; <a href="index.html">back to the board</a></div>')

    if not graded:
        out.append('<div class=note>Nothing has settled yet.</div>')
        out.append("</div></body></html>")
        Path(args.out).write_text("\n".join(out), encoding="utf-8")
        print(f"wrote {args.out}")
        return 0

    out.append('<div class=sect>Where it stands</div><div class=kpi>')
    for k, v, cls in (
        ("record", f'{t["w"]}-{t["l"]}' + (f'-{t["push"]}' if t["push"] else ""), "flat"),
        ("hit rate", f'{t["hit"]:.1f}%', "flat"),
        ("paper P&amp;L", f'{t["pnl"]:+,.2f}', _cls(t["pnl"])),
        ("ROI", f'{t["roi"]:+.1f}%', _cls(t["pnl"])),
    ):
        out.append(f'<div class=c><div class=k>{k}</div>'
                   f'<div class="v num {cls}">{v}</div></div>')
    out.append("</div>")

    out.append('<div class=sect>Model versus reality</div><div class=kpi>')
    for k, v, cls in (("staked", f'${t["staked"]:,.0f}', "flat"),
                      ("predicted", f'{t["predicted"]:+,.2f}', _cls(t["predicted"])),
                      ("actual", f'{t["pnl"]:+,.2f}', _cls(t["pnl"])),
                      ("gap", f'{t["gap"]:+,.2f}', _cls(t["gap"]))):
        out.append(f'<div class=c><div class=k>{k}</div>'
                   f'<div class="v num {cls}">{v}</div></div>')
    out.append("</div>")

    if t["n"] < 200:
        out.append(f'<div class=note>{t["n"]} of 200 settled. Too early to judge '
                   f'&mdash; read this as a hint, not a verdict.</div>')
    elif t["gap"] > -t["staked"] * 0.03:
        out.append('<div class=note>The model is tracking reality. '
                   'The edge looks real.</div>')
    elif t["gap"] > -t["staked"] * 0.10:
        out.append('<div class=note>Running behind prediction. '
                   'Consider raising the EV threshold.</div>')
    else:
        out.append('<div class=note>The model is behind prediction by more than '
                   '10% of stake. The fair prices may not be fair.</div>')

    for label, keyf in (("By league", lambda p: p["league"]),
                        ("By reference", ref_class),
                        ("By venue", lambda p: p["venue"]),
                        ("By side", lambda p: p["side"])):
        agg = {}
        for p, r, net in rows:
            k = keyf(p) or "?"
            a = agg.setdefault(k, dict(w=0, l=0, n=0, pnl=0.0, staked=0.0))
            a["n"] += 1
            a["pnl"] += net
            a["staked"] += float(p["stake"])
            if r["outcome"] == "win":
                a["w"] += 1
            elif r["outcome"] == "loss":
                a["l"] += 1
        out.append(f'<div class=sect>{label}</div>')
        out.append("<table><tr><th>&nbsp;</th><th class=r>plays</th>"
                   "<th class=r>W-L</th><th class=r>hit</th>"
                   "<th class=r>P&amp;L</th><th class=r>ROI</th></tr>")
        for k, a in sorted(agg.items(), key=lambda kv: -kv[1]["pnl"]):
            hit = (a["w"] / (a["w"] + a["l"]) * 100) if (a["w"] + a["l"]) else 0.0
            roi = (a["pnl"] / a["staked"] * 100) if a["staked"] else 0.0
            out.append(f'<tr><td>{H.escape(str(k))}</td>'
                       f'<td class="r num mut">{a["n"]}</td>'
                       f'<td class="r num">{a["w"]}-{a["l"]}</td>'
                       f'<td class="r num mut">{hit:.0f}%</td>'
                       f'<td class="r num {_cls(a["pnl"])}">{a["pnl"]:+,.2f}</td>'
                       f'<td class="r num {_cls(a["pnl"])}">{roi:+.1f}%</td></tr>')
        out.append("</table>")

    out.append('<div class=sect>Every settled play</div>')
    out.append("<table><tr><th>Player</th><th>Bet</th>"
               "<th class=r>Actual</th><th class=r>Price</th>"
               "<th class='r hidesm'>Book</th><th class='hidesm'>League</th>"
               "<th class=r>Result</th><th class=r>P&amp;L</th></tr>")
    for p, r, net in rows:
        oc = r["outcome"]
        pill = {"win": "win", "loss": "loss"}.get(oc, "pushp")
        out.append(
            f'<tr><td>{H.escape(p["player"] or "")}</td>'
            f'<td class=mut>{H.escape(bet_text(p))}</td>'
            f'<td class="r num">{H.escape(str(r["actual"]))}</td>'
            f'<td class="r num">{H.escape(str(p["price"]))}</td>'
            f'<td class="r mut hidesm">{H.escape(p["venue"])}</td>'
            f'<td class="mut hidesm">{H.escape(p["league"])}</td>'
            f'<td class=r><span class="pill {pill}">{oc}</span></td>'
            f'<td class="r num {_cls(net)}">{net:+,.2f}</td></tr>')
    out.append("</table></div></body></html>")

    Path(args.out).write_text("\n".join(out), encoding="utf-8")
    print(f"wrote {args.out}  ({t['n']} settled)")
    return 0


def clv_rows(per_price=False):
    """Every settled play that has a closing price, with what it was worth
    at the close.

    Beating the close means the price you took implied a lower probability
    than the sharp line finally settled on -- which is the same statement as
    the play still carrying positive EV when re-priced against the close.
    So closing EV is the metric, and its sign is the beat-the-close test.
    """
    picks, graded = load_graded(per_price)
    close = {(r["event_id"], r["odd_id"]): r
             for r in read_csv(CLOSING, CLOSING_COLS)}
    out = []
    for p, res in graded:
        c = close.get((p["event_id"], p["odd_id"]))
        if not c:
            continue
        try:
            cf = float(c["close_fair"])
            dec = 1.0 + profit(p["price"])
            lf = float(p["fair_prob"])
        except (TypeError, ValueError, KeyError):
            continue
        breakeven = 1.0 / dec
        out.append(dict(pick=p, res=res, close_fair=cf, logged_fair=lf,
                        breakeven=breakeven,
                        close_ev=cf * (dec - 1.0) - (1.0 - cf),
                        logged_ev=lf * (dec - 1.0) - (1.0 - lf),
                        clv_pts=cf - breakeven,
                        drift=cf - lf))
    return out


def cmd_clv(args):
    rows = clv_rows(args.per_price)
    print("=" * 62)
    print(f"  CLOSING LINE VALUE   {len(rows)} settled plays with a close")
    print("=" * 62)
    if not rows:
        print("\n  No closing prices captured yet. `log.py close` records them")
        print("  in the 90 minutes before kickoff; it needs to have run while")
        print("  these games were still upcoming, so the record starts now.")
        return 0
    beat = sum(1 for r in rows if r["close_ev"] > 0)
    avg_clv = sum(r["clv_pts"] for r in rows) / len(rows)
    avg_close_ev = sum(r["close_ev"] for r in rows) / len(rows)
    avg_logged_ev = sum(r["logged_ev"] for r in rows) / len(rows)
    stake = sum(float(r["pick"]["stake"]) for r in rows)
    pnl = sum(0.0 if r["res"]["outcome"] == "push"
              else (float(r["pick"]["stake"]) * profit(r["pick"]["price"])
                    if r["res"]["outcome"] == "win"
                    else -float(r["pick"]["stake"])) for r in rows)
    print(f"\n  beat the close      {beat}/{len(rows)}  ({beat/len(rows)*100:.1f}%)")
    print(f"  average CLV         {avg_clv*100:+.2f} points of probability")
    print(f"  EV claimed at bet   {avg_logged_ev*100:+.2f}%")
    print(f"  EV against close    {avg_close_ev*100:+.2f}%")
    print(f"  realised ROI        {pnl/stake*100:+.2f}%" if stake else "")
    held = avg_close_ev / avg_logged_ev if avg_logged_ev else 0.0
    print(f"\n  the close kept {held*100:.0f}% of the claimed edge")
    if avg_close_ev > 0.005:
        print("  VERDICT: the edge survives the close. It was real mispricing.")
    elif avg_close_ev > -0.005:
        print("  VERDICT: the edge vanishes at the close. You are getting fair\n"
              "  prices, not good ones -- break even before costs.")
    else:
        print("  VERDICT: negative at the close. The reference was behind the\n"
              "  market and these were the wrong side of a move.")
    print("\n  BY LEAGUE")
    lg = {}
    for r in rows:
        lg.setdefault(r["pick"]["league"], []).append(r)
    for k, v in sorted(lg.items(), key=lambda kv: -len(kv[1])):
        b = sum(1 for x in v if x["close_ev"] > 0)
        print(f"    {k:<10} n={len(v):<5} beat {b/len(v)*100:5.1f}%   "
              f"CLV {sum(x['clv_pts'] for x in v)/len(v)*100:+.2f} pts   "
              f"EV at close {sum(x['close_ev'] for x in v)/len(v)*100:+.2f}%")
    return 0


def cmd_report(args):
    picks, graded = load_graded(args.per_price)

    print("=" * 60)
    mode = "row per quote" if args.per_price else "one row per bet, best price"
    print(f"  PAPER RECORD   {len(graded)} settled   ({mode})")
    print("=" * 60)
    if not graded:
        print("\nNothing settled yet. Run `settle` after games finish.")
        return 0

    t = tally(graded)
    w, l, staked, pnl, predicted = t["w"], t["l"], t["staked"], t["pnl"], t["predicted"]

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
    ap.add_argument("cmd", choices=["scan","settle","close","clv",
                                    "report","page","daily"])
    ap.add_argument("--leagues", help="default: every league your key has")
    ap.add_argument("--min-ev", type=float, default=2.0)
    ap.add_argument("--per-price", action="store_true",
                    help="score every logged quote separately, inflating "
                         "volume by the number of books (old behaviour)")
    ap.add_argument("--markets", choices=["both", "props", "game"],
                    default="both",
                    help="player props, game markets, or both")
    ap.add_argument("--two-sided-only", action="store_true",
                    help="only plays priced off a two-sided devig of Pinnacle or Circa")
    ap.add_argument("--max-ev", type=float, default=15.0)
    ap.add_argument("--max-stale", type=float, default=45.0)
    ap.add_argument("--max-events", type=int, default=12)
    ap.add_argument("--max-events-settle", type=int, default=40)
    ap.add_argument("--max-age-days", type=float, default=21.0,
                    help="stop retrying events older than this")
    ap.add_argument("--before", type=float, default=90.0,
                    help="capture closing prices for games starting "
                         "within this many minutes")
    ap.add_argument("--stake", type=float, default=10.0)
    ap.add_argument("--sleep", type=float, default=1.2)
    ap.add_argument("--key")
    ap.add_argument("--out", default="docs/results.html",
                    help="where `page` writes the paper record")
    a = ap.parse_args()
    return {"scan":cmd_scan,"settle":cmd_settle,"close":cmd_close,"clv":cmd_clv,"report":cmd_report,
            "page":cmd_page,"daily":cmd_daily}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main() or 0)
