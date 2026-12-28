"""
volume.py -- project a receiving line from opportunity, not from outcome.

project.py asks: what has he averaged, and is this defence soft against his
position? Both halves are outcome averages, and the backtest says the
second half makes the estimate worse than leaving it out.

This asks the question the other way round:

    receptions  =  snaps  x  targets per snap  x  catch rate

Each term is estimated separately, recency-weighted, with a date cutoff, and
the noisy one is shrunk:

  snaps          recency-weighted offensive snaps. The leading indicator --
                 a role changes weeks before an average notices.
  targets/snap   how often the offence looks at him when he is on the field.
  catch rate     receptions per target, shrunk hard toward the league mean,
                 because a player with 9 targets has not earned his own rate.

The matchup term is a team completion rate allowed, built by adding up what
that defence's INDIVIDUAL defenders conceded (nflpub's coverage file) rather
than from a position-group table. Still a team number, but assembled from
measured per-defender results instead of touchdown counts.

Nothing here is wired into the board. It exists to be scored against
project.py in the same harness, on the same picks, and kept only if it wins.
"""

import statistics
import sys
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))

MIN_GAMES = 3
HALF_LIFE = 6.0

# A player needs this many targets before his own catch rate outweighs the
# league's. Below it he is mostly the league mean, which is the honest read.
CATCH_PRIOR_TARGETS = 25.0

_C = {}


def _stats():
    import stats
    return stats


def _pub():
    import nflpub
    return nflpub


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _ewma(vals, half_life=HALF_LIFE):
    if not vals:
        return None
    n = len(vals)
    w = [0.5 ** ((n - 1 - i) / half_life) for i in range(n)]
    return sum(v * wi for v, wi in zip(vals, w)) / sum(w)


def player_games(player_id, before=None):
    """His games, newest last, each carrying snaps where nflverse has them."""
    ck = ("pg", player_id, str(before))
    if ck in _C:
        return _C[ck]
    S, P = _stats(), _pub()
    # PFR dates a game by local kickoff, the odds feed by UTC, so a night
    # game lands a day apart in the two files. Match within one day or the
    # join silently drops every Saturday and Sunday night game.
    snaps = {}
    for r in P.load("NFL_snaps.csv.gz", P.SNAP_COLS):
        if r.get("player_id") == player_id and r.get("date"):
            snaps[r["date"][:10]] = r

    def snap_for(day):
        import datetime
        if day in snaps:
            return snaps[day]
        try:
            d0 = datetime.date.fromisoformat(day)
        except ValueError:
            return None
        for off in (-1, 1):
            k = (d0 + datetime.timedelta(days=off)).isoformat()
            if k in snaps:
                return snaps[k]
        return None
    out = []
    for r in S.load_rows("NFL"):
        if r.get("player_id") != player_id:
            continue
        d = (r.get("date") or "")[:10]
        if not d or (before and d >= str(before)[:10]):
            continue
        s = snap_for(d)
        out.append({
            "date": d,
            "targets": _f(r.get("receiving_targets")),
            "receptions": _f(r.get("receiving_receptions")),
            "snaps": _f(s.get("off_snaps")) if s else None,
            "snap_pct": _f(s.get("off_pct")) if s else None,
        })
    out.sort(key=lambda x: x["date"])
    _C[ck] = out
    return out


def league_catch_rate(before=None):
    ck = ("lcr", str(before))
    if ck in _C:
        return _C[ck]
    S = _stats()
    t = c = 0.0
    for r in S.load_rows("NFL"):
        d = (r.get("date") or "")[:10]
        if before and d >= str(before)[:10]:
            continue
        tv, cv = _f(r.get("receiving_targets")), _f(r.get("receiving_receptions"))
        if tv:
            t += tv
            c += cv or 0.0
    out = (c / t) if t else 0.65
    _C[ck] = out
    return out


def defense_catch_rate(opp, before=None):
    """Completion rate this defence allowed, summed over its own defenders.

    Built from measured per-defender targets and completions, not from a
    position-group touchdown table. Returns None when the coverage file has
    too little on them to say anything."""
    ck = ("dcr", opp, str(before))
    if ck in _C:
        return _C[ck]
    P = _pub()
    t = c = 0.0
    for r in P.load("NFL_cover.csv.gz", P.COVER_COLS):
        if r.get("team") != opp:
            continue
        d = (r.get("date") or "")[:10]
        if not d or (before and d >= str(before)[:10]):
            continue
        tv, cv = _f(r.get("targets")), _f(r.get("cmp_allowed"))
        if tv:
            t += tv
            c += cv or 0.0
    out = (c / t, t) if t >= 50 else (None, t)
    _C[ck] = out
    return out


def league_defense_catch_rate(before=None):
    ck = ("ldcr", str(before))
    if ck in _C:
        return _C[ck]
    P = _pub()
    t = c = 0.0
    for r in P.load("NFL_cover.csv.gz", P.COVER_COLS):
        d = (r.get("date") or "")[:10]
        if not d or (before and d >= str(before)[:10]):
            continue
        tv, cv = _f(r.get("targets")), _f(r.get("cmp_allowed"))
        if tv:
            t += tv
            c += cv or 0.0
    out = (c / t) if t else 0.63
    _C[ck] = out
    return out


def project_receptions(player_id, opp, before=None, last=8):
    """Expected receptions, and every term that produced it."""
    g = player_games(player_id, before=before)
    g = [x for x in g if x["targets"] is not None]
    if len(g) < MIN_GAMES:
        return None
    tail = g[-last:]

    with_snaps = [x for x in tail if x["snaps"]]
    if len(with_snaps) < MIN_GAMES:
        return None

    exp_snaps = _ewma([x["snaps"] for x in with_snaps])
    tps = [x["targets"] / x["snaps"] for x in with_snaps if x["snaps"]]
    exp_tps = _ewma(tps)
    if not exp_snaps or exp_tps is None:
        return None
    exp_targets = exp_snaps * exp_tps

    tot_t = sum(x["targets"] or 0 for x in tail)
    tot_c = sum(x["receptions"] or 0 for x in tail)
    lcr = league_catch_rate(before)
    k = CATCH_PRIOR_TARGETS
    catch = (tot_c + lcr * k) / (tot_t + k) if (tot_t + k) else lcr

    dcr, dtgt = defense_catch_rate(opp, before)
    ldcr = league_defense_catch_rate(before)
    if dcr and ldcr:
        mult = max(0.85, min(1.15, dcr / ldcr))
    else:
        mult = 1.0

    proj = exp_targets * catch * mult
    return {
        "projection": round(proj, 2),
        "exp_snaps": round(exp_snaps, 1),
        "targets_per_snap": round(exp_tps, 4),
        "exp_targets": round(exp_targets, 2),
        "catch_rate": round(catch, 3),
        "league_catch_rate": round(lcr, 3),
        "defense_mult": round(mult, 3),
        "defense_cmp_allowed": round(dcr, 3) if dcr else None,
        "defense_targets_on_file": int(dtgt),
        "games_used": len(tail),
        "games_with_snaps": len(with_snaps),
    }
