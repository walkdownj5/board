#!/usr/bin/env python3
"""
edge.py - find where YOUR venues disagree with the sharpest book.

Reference:  Pinnacle (fallback Circa, then the feed's consensus fair odds),
            properly two-sided devigged. Pinnacle's no-vig price is the
            closest thing to a true probability that exists.

Target:     only venues legal from Texas -- Novig, Kalshi, ProphetX,
            Polymarket, PrizePicks, Underdog, Sleeper, Fliff.

A play qualifies when a target venue prices the SAME market at the SAME
line better than Pinnacle's fair probability by more than your threshold.

    python3 edge.py --league NFL
    python3 edge.py --league NFL --venues novig,kalshi --min-ev 3
    python3 edge.py --from-raw ~/raw          # offline, no API calls
    python3 edge.py --league NBA --save-picks # log them to paper.db

Standard library only.
"""

import argparse
import glob
import json
import math
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

BASE = "https://api.sportsgameodds.com/v2/events"
LEAGUES_URL = "https://api.sportsgameodds.com/v2/leagues/"

# Sports worth scanning. Politics, TV and weather are excluded: Pinnacle
# doesn't price them, so there is no sharp reference and EV would be noise.
SCAN_SPORTS = {"FOOTBALL", "BASKETBALL", "HOCKEY", "SOCCER", "BASEBALL",
               "TENNIS", "GOLF", "MMA", "HANDBALL"}
KEY_FILE = Path.home() / ".sgo_key"
DB = Path(__file__).parent / "paper.db"

# Sharp books, best first. The first one present sets the fair price.
REFERENCES = ["pinnacle", "circa"]

# Books whose prices in this feed are real quotes. "all" means every book
# except the reference books, the DFS placeholders and the junk entries.
NEVER_TARGET = {"unknown", "consensus", "average"}

# Venues legal from Texas -- marked in the output so you know which plays
# you can personally take, without hiding the rest from the people you post for.
# PrizePicks, Underdog and Sleeper are deliberately absent: the feed reports
# every one of their lines as exactly +100, which is a placeholder, not a
# quote. Any "edge" computed against it is fictional.
TX_VENUES = ["novig", "kalshi", "prophetexchange", "polymarket", "fliff"]
MINE = set(TX_VENUES)

# DFS apps with no real odds in the feed. Opt in with --allow-dfs if you
# ever want to eyeball them, but do not bet off those numbers.
DFS_PLACEHOLDER = ["prizepicks", "underdog", "sleeper"]

NOT_PLAYER = {"all", "home", "away", "side1", "side2"}

# Game markets worth scanning. Moneyline, spread and total on the full game.
# The exotics -- three-way, first-to-score, race-to -- are left out: they are
# thin, priced loosely, and not what anyone is trying to bet.
GAME_BET_TYPES = {"ml", "sp", "ou"}
GAME_PERIODS = {"game", "reg"}
# The score itself. firstToScore, largestLead and the rest are novelties.
GAME_STATS = {"points"}

# How many other books must price both sides before their median is used as
# the reference. Below this it is not a consensus, it is a couple of quotes.
MIN_CONSENSUS_BOOKS = 3


def implied(odds):
    o = float(odds)
    return abs(o) / (abs(o) + 100.0) if o < 0 else 100.0 / (o + 100.0)


def profit_per_unit(odds):
    o = float(odds)
    return 100.0 / abs(o) if o < 0 else o / 100.0


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def devig_pair(odds_a, odds_b):
    """Two-sided devig. Returns the fair probability of side A.

    Proportional: assumes the book spread its vig evenly over both sides.
    No longer what the board prices on -- see DEVIG below. It carries a
    favourite-longshot bias, measured at 2.8 points of overstated win
    probability across 4,600 settled plays. Kept as the fallback and as a
    shadow that calib.py still scores."""
    pa, pb = implied(odds_a), implied(odds_b)
    total = pa + pb
    return pa / total if total > 0 else None


def devig_power(odds_a, odds_b, tol=1e-10):
    """Find k with pa^k + pb^k = 1, return pa^k.

    Raising both sides to a power pulls the favourite up and the longshot
    down, which is the direction a book's vig actually leans."""
    pa, pb = implied(odds_a), implied(odds_b)
    if not (0 < pa < 1 and 0 < pb < 1):
        return None
    lo, hi, k = 0.2, 6.0, 1.0
    for _ in range(200):
        k = (lo + hi) / 2
        s = pa ** k + pb ** k
        if abs(s - 1.0) < tol:
            break
        if s > 1.0:
            lo = k
        else:
            hi = k
    return pa ** k


def devig_shin(odds_a, odds_b, tol=1e-12):
    """Shin's method. Solves for the share of money the book treats as
    informed, which is why it charges the longshot more."""
    pa, pb = implied(odds_a), implied(odds_b)
    s = pa + pb
    if s <= 0 or not (0 < pa < 1 and 0 < pb < 1):
        return None

    def shin_p(p, z):
        root = z * z + 4 * (1 - z) * p * p / s
        return (math.sqrt(root) - z) / (2 * (1 - z)) if root >= 0 else None

    lo, hi, z = 0.0, 0.99, 0.0
    for _ in range(300):
        z = (lo + hi) / 2
        a, b = shin_p(pa, z), shin_p(pb, z)
        if a is None or b is None:
            return None
        if abs(a + b - 1.0) < tol:
            break
        if a + b > 1.0:
            lo = z
        else:
            hi = z
    return shin_p(pa, z)


def _two_sided(odds, odd_id, line=None, odd=None):
    """Every book pricing both sides of this market, devigged.

    `line` matters: a book quoting the same market at 22.5 agrees with
    itself and still says nothing about a bet at 24.5. Without this the
    consensus quietly mixes different bets together."""
    # The feed names the other side for us, which matters for moneylines
    # and spreads: their sides are -home and -away, not -over and -under,
    # so guessing from the suffix found nothing and every game market fell
    # back to the single-book reference.
    other = (odd or {}).get("opposingOddID")
    if not other:
        for a, b in (("-over", "-under"), ("-under", "-over"),
                     ("-yes", "-no"), ("-no", "-yes"),
                     ("-home", "-away"), ("-away", "-home")):
            if odd_id.endswith(a):
                other = odd_id[: -len(a)] + b
                break
    if not other or other not in odds:
        return {}
    a_books = (odds.get(odd_id) or {}).get("byBookmaker") or {}
    b_books = (odds.get(other) or {}).get("byBookmaker") or {}
    out = {}
    for book, a in a_books.items():
        b = b_books.get(book)
        if not (isinstance(a, dict) and isinstance(b, dict)):
            continue
        if not (a.get("odds") and b.get("odds")):
            continue
        la, lb = _f(a.get("overUnder") or a.get("spread")), _f(b.get("overUnder") or b.get("spread"))
        if la is not None and lb is not None and abs(la - lb) > 1e-9:
            continue
        if line is not None:
            if la is None or abs(la - line) > 1e-9:
                continue
        elif la is not None:
            continue
        pa, pb = implied(a["odds"]), implied(b["odds"])
        if pa + pb > 0:
            # The consensus median is what most plays are actually priced
            # against, so the devig used here is the one that matters most.
            v = _devig(a["odds"], b["odds"])
            if v is not None:
                out[book] = v
    return out


def _consensus(odds, odd_id, odd, exclude=None, line=None):
    """Median of the other books. Leaving out the one being bet matters:
    including it is what turns the best of thirty noisy quotes into an
    apparent edge."""
    vals = sorted(v for b, v in _two_sided(odds, odd_id, line, odd).items()
                  if b != exclude)
    return vals[len(vals) // 2] if vals else None


def _book_count(odds, odd_id, line=None, odd=None):
    return len(_two_sided(odds, odd_id, line, odd))


def _worst_ev(fair_p, shadow, price):
    """EV under whichever devig likes this bet least."""
    probs = [fair_p]
    if shadow:
        probs += [v for v in shadow.values() if v is not None]
    probs = [p for p in probs if p is not None]
    if not probs:
        return None
    try:
        pay = 1 + profit_per_unit(price)
    except Exception:
        return None
    return min(p * pay - 1 for p in probs)


# Which devig the board actually prices on. Proportional spreads the vig
# evenly over both sides; books do not -- they load it onto the longshot, so
# proportional hands the longshot a fair probability that is too high and the
# board buys longshots that were never +EV. Measured over 4,600 settled plays:
# proportional claimed 42.9% and hit 40.2%, shin claimed 40.0% and hit 40.9%.
# A 2.8-point overstatement is most of the edge these bets are chasing.
DEVIG = "shin"

_DEVIG_FNS = {}


def _devig(odds_a, odds_b):
    """Fair probability of side A under the configured method.

    Falls back to proportional if the chosen method fails to converge, which
    shin can do on a badly crossed pair. Returning nothing there would drop
    the play entirely; proportional is wrong in a known direction, which is
    better than silently losing the market.
    """
    fn = _DEVIG_FNS.get(DEVIG, devig_pair)
    try:
        v = fn(odds_a, odds_b)
    except Exception:
        v = None
    if v is None or not (0.0 < v < 1.0):
        try:
            v = devig_pair(odds_a, odds_b)
        except Exception:
            return None
    return v


def devig_all(odds_a, odds_b):
    """Every method, for the shadow columns. Cheap: it is arithmetic."""
    out = {}
    for name, fn in (("proportional", devig_pair), ("power", devig_power),
                     ("shin", devig_shin)):
        try:
            out[name] = fn(odds_a, odds_b)
        except Exception:
            out[name] = None
    return out


_DEVIG_FNS.update({"proportional": devig_pair, "power": devig_power,
                   "shin": devig_shin})


# ------------------------------------------------------------------ fetching

def read_key(cli=None):
    if cli:
        return cli.strip()
    if os.environ.get("SGO_KEY"):
        return os.environ["SGO_KEY"].strip()
    if KEY_FILE.exists():
        return KEY_FILE.read_text().strip()
    sys.exit(f"No API key in {KEY_FILE}")


def discover(key, sports=None):
    """Ask the API which leagues this key actually has. No guessing at IDs."""
    req = urllib.request.Request(
        f"{LEAGUES_URL}?apiKey={key}",
        headers={"Accept": "application/json", "User-Agent": "board/1.0"})
    with urllib.request.urlopen(req, timeout=40) as r:
        data = json.load(r)
    want = sports or SCAN_SPORTS
    out = []
    for row in (data.get("data") or []):
        if row.get("enabled") is False:
            continue
        if row.get("sportID") in want and row.get("leagueID"):
            out.append(row["leagueID"])
    return sorted(set(out))


def api(key, **params):
    params["apiKey"] = key
    url = f"{BASE}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={
        "Accept": "application/json", "User-Agent": "edge/1.0"})
    waits = [10, 25, 60, 120]
    for attempt in range(len(waits) + 1):
        try:
            with urllib.request.urlopen(req, timeout=45) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and attempt < len(waits):
                hold = waits[attempt]
                try:
                    hold = max(hold, int(e.headers.get("Retry-After") or 0))
                except (TypeError, ValueError):
                    pass
                print(f"    {e.code}, waiting {hold}s", file=sys.stderr)
                time.sleep(hold)
                continue
            body = ""
            try:
                body = e.read().decode("utf-8", "replace")[:300]
            except Exception:
                pass
            raise RuntimeError(f"HTTP {e.code}: {body}") from None
        except urllib.error.URLError as e:
            if attempt < len(waits):
                time.sleep(waits[attempt])
                continue
            raise RuntimeError(f"unreachable: {e.reason}") from None


# ------------------------------------------------------------------ the core

def _age_minutes(book):
    """How long ago this book last moved, in minutes. None if it won't say."""
    ts = book.get("lastUpdatedAt") if isinstance(book, dict) else None
    if not ts:
        return None
    try:
        t = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    return (datetime.now(timezone.utc) - t).total_seconds() / 60


def _side_name(teams, odd, matchup):
    """Who the bet is on when it is not a player: a team, or the game."""
    ent = str(odd.get("statEntityID", "")).lower()
    if ent in ("home", "away"):
        t = teams.get(ent) or {}
        return ((t.get("names") or {}).get("short")
                or (t.get("names") or {}).get("medium")
                or ent.title())
    return matchup or "Game"


def classify(oid, odd):
    """prop, game, or None for the exotics we do not want.

    The board only ever scanned player props. Moneylines and totals are the
    markets the reference book is actually sharp on, so leaving them out was
    leaving out the part most likely to work."""
    ent = str(odd.get("statEntityID", "")).lower()
    if ent not in NOT_PLAYER:
        return "prop"
    bt = str(odd.get("betTypeID", "")).lower()
    per = str(odd.get("periodID", "")).lower()
    stat = str(odd.get("statID", "") or oid.split("-")[0]).lower()
    if bt in GAME_BET_TYPES and per in GAME_PERIODS and stat in GAME_STATS:
        return "game"
    return None


def find_edges(payload, venues, min_ev, max_ev, max_stale, funnel=None,
               require_sharp=True, prob_lo=0.25, prob_hi=0.75, markets="both",
               two_sided_only=False):
    out = []
    F = funnel if funnel is not None else {}
    def bump(k, n=1):
        F[k] = F.get(k, 0) + n
    for ev in (payload.get("data") or []):
        if not isinstance(ev, dict):
            continue
        names = {pid: (p.get("name") or (p.get("names") or {}).get("display"))
                 for pid, p in (ev.get("players") or {}).items()
                 if isinstance(p, dict)}
        teams = ev.get("teams") or {}
        matchup = (f"{(teams.get('away') or {}).get('names',{}).get('short','')}"
                   f" @ {(teams.get('home') or {}).get('names',{}).get('short','')}")
        odds = ev.get("odds") or {}

        for oid, odd in odds.items():
            if not isinstance(odd, dict):
                continue
            kind = classify(oid, odd)
            if kind is None:
                continue
            if markets == "props" and kind != "prop":
                continue
            if markets == "game" and kind != "game":
                continue
            bump("player props" if kind == "prop" else "game markets")
            if odd.get("cancelled") or odd.get("started"):
                bump("dropped: started/cancelled")
                continue

            books = odd.get("byBookmaker") or {}
            if not isinstance(books, dict):
                continue

            if venues == ["all"]:
                usable = [b for b in books
                          if b not in NEVER_TARGET and b not in REFERENCES
                          and b not in DFS_PLACEHOLDER]
                if not usable:
                    bump("dropped: no usable book prices it")
                    continue
            elif not any(v in books for v in venues):
                bump("dropped: no target venue prices it")
                continue
            bump("priced by a target venue")

            # --- establish the fair probability -----------------------------
            fair_p, ref_name, ref_line, shadow = None, None, None, None
            ref_age_out = None
            ref_px = ref_px_opp = None
            for ref in REFERENCES:
                rb = books.get(ref)
                if not isinstance(rb, dict) or not rb.get("odds"):
                    continue
                ref_line = _f(rb.get("overUnder") or rb.get("spread"))
                opp_id = odd.get("opposingOddID")
                opp = odds.get(opp_id) if opp_id else None
                opp_rb = (opp.get("byBookmaker") or {}).get(ref) if isinstance(opp, dict) else None

                if isinstance(opp_rb, dict) and opp_rb.get("odds"):
                    opp_line = _f(opp_rb.get("overUnder") or opp_rb.get("spread"))
                    # both sides must be the same line for the devig to mean anything
                    if ref_line is None or opp_line is None or abs(ref_line - opp_line) < 1e-9:
                        # Freshness was checked on the venue and never on
                        # the reference. A stale reference against a fresh
                        # venue is the edge backwards: the venue has moved
                        # to the true price and the reference has not, so
                        # betting it means taking the wrong side of a move
                        # that already happened.
                        ref_age = _age_minutes(rb)
                        if max_stale and ref_age is not None and ref_age > max_stale:
                            bump("dropped: reference price too stale")
                            continue
                        fair_p = _devig(rb["odds"], opp_rb["odds"])
                        ref_name = f"{ref} (2-sided)"
                        # The two raw quotes the fair price was devigged
                        # from. The percentage alone cannot be checked
                        # against a screen; these can.
                        ref_px, ref_px_opp = str(rb["odds"]), str(opp_rb["odds"])
                        ref_age_out = ref_age
                        # Shadow columns. The board now prices on DEVIG
                        # (shin); these ride along so a forward test can keep
                        # scoring the methods without re-fetching odds.
                        shadow = devig_all(rb["odds"], opp_rb["odds"])
                if fair_p is None:
                    # Only one side of the reference exists, so there is no
                    # pair to devig. implied() on it would carry the full vig
                    # -- at -110 that is ~2.4 points of fake edge, which is
                    # most of a 2% threshold. The feed's own fairOdds is a
                    # devigged consensus, so prefer it and fall back only as
                    # a last resort, clearly labelled.
                    ff = odd.get("fairOdds")
                    if ff:
                        fair_p = implied(ff)
                        ref_name = f"{ref} 1-sided, devigged consensus"
                    else:
                        fair_p = implied(rb["odds"])
                        ref_name = f"{ref} (1-sided, VIG INCLUDED)"
                break

            if fair_p is not None:
                bump(f"reference: {ref_name.split(' ')[0]}")
            # Counted one row per distinct bet instead of once per book, the
            # settled record says only a true two-sided devig of the sharp
            # reference makes money: +15.9% over 295 NFL prop bets, against
            # -5.9% consensus-only and -2.6% on the one-sided fallback.
            if two_sided_only and not str(ref_name or "").endswith("(2-sided)"):
                bump("dropped: no two-sided sharp reference")
                continue
            if fair_p is None:
                if require_sharp:
                    bump("dropped: no Pinnacle/Circa price")
                    continue
                ff = odd.get("fairOdds")
                if not ff:
                    bump("dropped: no reference price at all")
                    continue
                bump("reference: consensus (no Pinnacle/Circa)")
                fair_p = implied(ff)
                ref_name = "consensus"
                ref_line = _f(odd.get("fairOverUnder") or odd.get("bookOverUnder"))

            # The band is applied per venue below, against the reference
            # actually used. Here it only skips obvious waste.
            if fair_p is not None and not (0.02 <= fair_p <= 0.98):
                bump("dropped: longshot/lock, outside probability band")
                continue

            # --- compare every target venue ---------------------------------
            targets = (list(books.keys()) if venues == ["all"] else venues)
            for v in targets:
                if v in NEVER_TARGET or v in REFERENCES:
                    continue                      # never bet into your own reference
                if v in DFS_PLACEHOLDER:
                    continue                      # their price is always +100
                vb = books.get(v)
                if not isinstance(vb, dict) or vb.get("available") is False:
                    continue
                price = vb.get("odds")
                if not price:
                    continue
                v_line = _f(vb.get("overUnder") or vb.get("spread"))
                if (v_line is None) != (ref_line is None):
                    bump("dropped: line present on one side only")
                    continue
                if v_line is not None and abs(v_line - ref_line) > 1e-9:
                    bump("dropped: venue on a different line")
                    continue
                bump("line matches reference")

                if max_stale:
                    ts = vb.get("lastUpdatedAt")
                    if ts:
                        try:
                            t = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
                            age = (datetime.now(timezone.utc) - t).total_seconds() / 60
                            if age > max_stale:
                                bump("dropped: price too stale")
                                continue
                        except (ValueError, TypeError):
                            pass

                # The reference is the market, not one book. Pinnacle is
                # sharp on sides and totals and thin on props, and on the
                # settled plays its devigged price scored no better than
                # guessing the base rate. The median of every OTHER book --
                # leaving out the one being bet, since including it is what
                # turns the best of thirty noisy quotes into an edge --
                # beat it on Brier and on realised ROI. Pinnacle is still
                # in the median, and still logged on its own.
                peers = sorted(pp for bk, pp in
                               _two_sided(odds, oid, v_line, odd).items()
                               if bk != v)
                if two_sided_only and fair_p is not None:
                    # Never let the peer median overwrite a sharp two-sided
                    # price. That override is what quietly turned this into a
                    # consensus board, and the consensus rows are the losses.
                    fair_use = fair_p
                    ref_used = ref_name
                elif len(peers) >= MIN_CONSENSUS_BOOKS:
                    fair_use = peers[len(peers) // 2]
                    ref_used = f"consensus of {len(peers)} books"
                elif fair_p is not None:
                    fair_use = fair_p
                    ref_used = ref_name
                else:
                    bump("dropped: no reference")
                    continue
                # Props get the narrow band: a small error on a longshot
                # swings the price hard. Moneylines and totals are liquid
                # and well priced, and a -300 favourite at 75% is an
                # ordinary bet, not a lock, so they get room.
                lo, hi = (prob_lo, prob_hi) if kind == "prop" else (0.10, 0.90)
                if not (lo <= fair_use <= hi):
                    bump("dropped: outside the probability band")
                    continue
                try:
                    ev_val = fair_use * profit_per_unit(price) - (1.0 - fair_use)
                except (ValueError, TypeError, ZeroDivisionError):
                    continue
                bump("priced, fresh, line-matched")
                if ev_val < min_ev:
                    bump("dropped: EV below threshold")
                    continue
                if ev_val > max_ev:
                    bump("dropped: EV implausibly high")
                    continue

                out.append({
                    "event_id": ev.get("eventID"), "odd_id": oid,
                    "player_id": odd.get("playerID") or "",
                    "matchup": matchup,
                    "player": (names.get(odd.get("playerID"))
                               or odd.get("playerID")
                               or _side_name(teams, odd, matchup)),
                    "fair_power": shadow.get("power") if shadow else None,
                    "fair_shin": shadow.get("shin") if shadow else None,
                    # The edge under the least generous of the three devigs.
                    # A play that only clears on proportional is a play whose
                    # edge may be nothing but that method's longshot bias.
                    "ev_worst": _worst_ev(fair_use, shadow, price),
                    # Shadow pricing, logged live so a forward test cannot
                    # read the result the way a post-game refetch can.
                    # consensus: the median two-sided devig across every
                    # other book, which is less noisy than any one of them.
                    # sgo_fair: the feed's own cross-book fair price.
                    "fair_consensus": _consensus(odds, oid, odd, v, v_line),
                    "fair_sgo": (implied(odd["fairOdds"])
                                 if odd.get("fairOdds") else None),
                    "n_books": _book_count(odds, oid, v_line, odd),
                    # Logged so the forward test can ask whether an edge
                    # against an old reference is worth anything.
                    "ref_age_min": (round(ref_age_out, 1)
                                    if ref_age_out is not None else None),
                    "venue_age_min": (lambda a: round(a, 1) if a is not None else None)(_age_minutes(vb)),
                    "market": odd.get("statID", "?"), "side": odd.get("sideID", ""),
                    # The feed's own label. Authoritative: for NHL it is how we
                    # learned that statID "points" means goals, not points.
                    "market_name": odd.get("marketName") or "",
                    "line": v_line, "venue": v, "price": str(price),
                    "mine": v in MINE,
                    "fair_p": fair_use, "ref": ref_used,
                    "ref_px": ref_px, "ref_px_opp": ref_px_opp,
                    # Pinnacle on its own, kept so the two can keep being
                    # compared now that it is no longer what we price on.
                    "fair_pinnacle": fair_p,
                    "ref_price": (books.get((ref_name or "").split()[0], {})
                                  or {}).get("odds", ""),
                    "kind": kind,
                    "ev": ev_val,
                })
    out.sort(key=lambda r: -r["ev"])
    return out


def show(rows, bankroll, unit):
    print(f"\n{'='*70}")
    print(f"  {len(rows)} plays at venues you can legally use")
    print(f"{'='*70}")
    if not rows:
        print("\nNothing clears. Normal. Do not lower the threshold to find something.")
        return
    for r in rows:
        ln = f" {r['line']:g}" if r["line"] is not None else ""
        mark = " *" if r.get("mine") else "  "
        print(f"\n  {r['ev']*100:+5.1f}%{mark} {r['venue'].upper():<16} "
              f"{r['player']} {r['side']}{ln} {r['market']}")
        print(f"          price {r['price']:<8} fair {r['fair_p']*100:5.1f}%"
              f"   ref: {r['ref']}")
        print(f"          stake ${unit:,.2f}   [{r['matchup']}]")
    n_mine = sum(1 for r in rows if r.get("mine"))
    print(f"\n  Flat ${unit:,.0f} a play. Confirm the price is still there before you take it.")
    print(f"  * = one of the {n_mine} you can legally take from Texas "
          f"({len(rows)-n_mine} are for people in other states).")


def save_picks(rows, unit):
    if not DB.exists():
        print(f"\n(no {DB} yet -- run paper.py once to create it)")
        return
    conn = sqlite3.connect(DB)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    n = 0
    for r in rows:
        try:
            conn.execute("""INSERT INTO picks
              (ran_at, event_id, odd_id, league, matchup, player, market, side,
               book, book_line, book_odds, fair_odds, fair_line, ev, kelly, stake)
              VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
              (now, r["event_id"], r["odd_id"], "", r["matchup"], r["player"],
               r["market"], r["side"], r["venue"], r["line"], r["price"],
               f"{r['fair_p']:.4f}", r["line"], r["ev"], 0.0, unit))
            n += 1
        except sqlite3.IntegrityError:
            pass
    conn.commit()
    print(f"\nlogged {n} new paper picks to {DB.name}")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
            formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--league", default="NFL")
    ap.add_argument("--venues", default="all",
                    help="'all' for every book (what you post), or a comma list. "
                         "Use --mine for just the Texas-legal ones.")
    ap.add_argument("--mine", action="store_true",
                    help="only venues you can legally use from Texas")
    ap.add_argument("--min-ev", type=float, default=2.0)
    ap.add_argument("--max-ev", type=float, default=15.0)
    ap.add_argument("--max-stale", type=float, default=45.0)
    ap.add_argument("--max-events", type=int, default=20)
    ap.add_argument("--unit", type=float, default=10.0)
    ap.add_argument("--bankroll", type=float, default=1000.0)
    ap.add_argument("--from-raw", help="read saved JSON instead of calling the API")
    ap.add_argument("--save-picks", action="store_true")
    ap.add_argument("--key")
    ap.add_argument("--allow-consensus", action="store_true",
                    help="fall back to the 65-book consensus when Pinnacle and "
                         "Circa don't price a market (weaker reference)")
    ap.add_argument("--allow-dfs", action="store_true",
                    help="include PrizePicks/Underdog/Sleeper. Their prices in "
                         "this feed are all +100 placeholders -- do not bet them")
    ap.add_argument("--prob-lo", type=float, default=25.0,
                    help="skip markets with fair probability below this")
    ap.add_argument("--prob-hi", type=float, default=75.0,
                    help="skip markets with fair probability above this")
    ap.add_argument("--top", type=int, default=0,
                    help="show only the best N plays (0 = all)")
    ap.add_argument("--debug", action="store_true",
                    help="show where every market got filtered out")
    args = ap.parse_args()

    venues = (TX_VENUES if args.mine
              else [v.strip().lower() for v in args.venues.split(",") if v.strip()])
    if args.allow_dfs:
        venues += DFS_PLACEHOLDER
        print("WARNING: DFS venues included. Every price they publish in this "
              "feed is +100, a placeholder. Do not bet off these numbers.")

    payloads = []
    if args.from_raw:
        files = sorted(glob.glob(os.path.join(os.path.expanduser(args.from_raw), "*.json")))
        if not files:
            sys.exit(f"no json files in {args.from_raw}")
        print(f"reading {len(files)} saved file(s) -- no API calls")
        for f in files:
            try:
                payloads.append(json.loads(Path(f).read_text()))
            except (json.JSONDecodeError, OSError):
                continue
    else:
        try:
            payloads.append(api(read_key(args.key), leagueID=args.league.upper(),
                                oddsAvailable="true", limit=str(args.max_events)))
        except RuntimeError as e:
            print(f"FETCH FAILED: {e}", file=sys.stderr)
            return 1

    def dedup_key(r):
        # "yes X" and "over 0.5 X" are the same bet; so are their negations.
        side = str(r["side"]).lower()
        line = r["line"]
        if side in ("yes", "over") and (line is None or abs(line - 0.5) < 1e-9):
            side, line = "over", 0.5
        elif side in ("no", "under") and (line is None or abs(line - 0.5) < 1e-9):
            side, line = "under", 0.5
        return (r["player"], r["market"], line, side, r["venue"])

    rows, seen, funnel = [], {}, {}
    for p in payloads:
        for r in find_edges(p, venues, args.min_ev / 100.0,
                            args.max_ev / 100.0, args.max_stale, funnel,
                            not args.allow_consensus,
                            args.prob_lo / 100.0, args.prob_hi / 100.0):
            # later files are newer, so a repeat overwrites the stale quote
            seen[dedup_key(r)] = r
    rows = list(seen.values())
    rows.sort(key=lambda r: -r["ev"])
    if args.top:
        rows = rows[:args.top]

    if args.debug:
        print("\n--- FUNNEL: where everything went ---")
        for k in ("player props", "dropped: started/cancelled",
                  "dropped: no TX venue prices it", "priced by a TX venue",
                  "reference: pinnacle", "reference: circa",
                  "reference: consensus (no Pinnacle/Circa)",
                  "dropped: no reference price at all",
                  "line matches reference", "dropped: venue on a different line",
                  "dropped: line present on one side only",
                  "dropped: price too stale", "priced, fresh, line-matched",
                  "dropped: EV below threshold", "dropped: EV implausibly high"):
            if k in funnel:
                print(f"  {k:<44}{funnel[k]:>9,}")

    show(rows, args.bankroll, args.unit)
    if rows:
        from collections import Counter
        c = Counter(r["venue"] for r in rows)
        print("\n  by venue: " + ", ".join(f"{k} {v}" for k, v in c.most_common()))
        refs = Counter(r["ref"] for r in rows)
        print("  fair price from: " + ", ".join(f"{k} {v}" for k, v in refs.most_common()))
    if args.save_picks:
        save_picks(rows, args.unit)
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
