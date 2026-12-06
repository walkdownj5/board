#!/usr/bin/env python3
"""
sim.py -- a second opinion on a line, from the player rather than the market.

Everything the board does today reads one market against another: this book
against Pinnacle. That finds stale prices, but it can only ever tell you
what the market already thinks. It cannot say a line is beatable.

This builds a distribution from the player's own game log and reads the
probability off it. Independent of the book, which is the point, and also
the reason it is not allowed near a play until the calibration page says it
has earned it.

    sim.py prob --league NBA --player JAYSON_TATUM_1_NBA \\
                --stat points --line 24.5 --side over
    sim.py grid --league NBA --player X --stats points,rebounds
    sim.py score                    Brier against the settled plays

Method. Games are weighted by recency on a half-life, so a player who moved
into the starting lineup is not judged on October. Counting stats get a
negative binomial fitted by moments, falling back to Poisson when the log is
not overdispersed -- basketball and hockey counts almost always are. Large
continuous stats get a lognormal. The survival function is evaluated
analytically, not sampled, which keeps it fast enough to run on every prop.

Multi-stat legs on one player resample whole games, so the correlation
between his points and his rebounds is the real one rather than an assumed
independence.
"""

import argparse
import importlib.util
import math
import random
import sys
from pathlib import Path

HERE = Path(__file__).parent


def _load(name):
    spec = importlib.util.spec_from_file_location(name, HERE / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


S = _load("stats")

HALF_LIFE = 10.0      # games; a month of basketball
MIN_GAMES = 8         # below this the log says too little to model
MAX_COUNT_MEAN = 60   # above this, treat the stat as continuous


# ------------------------------------------------------------- the log

_BY_PLAYER = {}


def _player_rows(league):
    ck = (str(S.LOGS), league.upper())
    if ck not in _BY_PLAYER:
        idx = {}
        for r in S.load_rows(league):
            idx.setdefault(r.get("player_id", ""), []).append(r)
        for v in idx.values():
            v.sort(key=lambda r: r.get("date", ""))
        _BY_PLAYER[ck] = idx
    return _BY_PLAYER[ck]


def series(league, player_id, stat, season_start=None, before=None):
    """(values, weights), oldest first, weighted towards recent games.

    `before` cuts the log off at a date. Scoring the model without it reads
    the game being predicted straight out of the training data, which is
    how a useless model looks excellent."""
    rows = _player_rows(league).get(player_id, [])
    if season_start:
        rows = [r for r in rows if r.get("date", "") >= season_start]
    if before:
        rows = [r for r in rows if r.get("date", "") < before]
    vals = []
    for r in rows:
        v = _combo(r, stat)
        if v is not None:
            vals.append(v)
    if not vals:
        return [], []
    n = len(vals)
    weights = [0.5 ** ((n - 1 - i) / HALF_LIFE) for i in range(n)]
    return vals, weights


def _combo(row, stat):
    """A stat, or the sum of its parts when the feed did not carry it."""
    v = row.get(stat)
    if v not in (None, ""):
        try:
            return float(v)
        except ValueError:
            return None
    if "+" not in stat:
        return None
    total = 0.0
    for part in stat.split("+"):
        pv = row.get(part.strip())
        if pv in (None, ""):
            return None
        try:
            total += float(pv)
        except ValueError:
            return None
    return total


def moments(vals, weights):
    tw = sum(weights)
    if tw <= 0:
        return None, None
    m = sum(v * w for v, w in zip(vals, weights)) / tw
    var = sum(w * (v - m) ** 2 for v, w in zip(vals, weights)) / tw
    return m, var


# ------------------------------------------------- analytic distributions

def _poisson_sf(k, lam):
    """P(X > k) for integer k. Summed directly; k is small here."""
    if lam <= 0:
        return 0.0
    cdf, term = 0.0, math.exp(-lam)
    cdf += term
    for i in range(1, int(k) + 1):
        term *= lam / i
        cdf += term
    return max(0.0, min(1.0, 1.0 - cdf))


def _nbinom_sf(k, r, p):
    """P(X > k) for a negative binomial with shape r and success prob p."""
    if r <= 0 or not (0 < p < 1):
        return None
    logp, log1mp = math.log(p), math.log1p(-p)
    cdf = 0.0
    for x in range(0, int(k) + 1):
        lg = (math.lgamma(x + r) - math.lgamma(r) - math.lgamma(x + 1)
              + r * logp + x * log1mp)
        cdf += math.exp(lg)
        if cdf >= 1.0:
            return 0.0
    return max(0.0, min(1.0, 1.0 - cdf))


def _lognormal_sf(x, m, var):
    """P(X > x) for a lognormal matched to this mean and variance."""
    if x <= 0:
        return 1.0
    if m <= 0 or var <= 0:
        return 0.0
    sigma2 = math.log(1.0 + var / (m * m))
    if sigma2 <= 0:
        return 1.0 if m > x else 0.0
    mu = math.log(m) - sigma2 / 2
    z = (math.log(x) - mu) / math.sqrt(sigma2)
    return 0.5 * math.erfc(z / math.sqrt(2))


def _param_sf(vals, weights, line):
    """Fitted distribution. Assumes a shape, which is its whole weakness."""
    m, var = moments(vals, weights)
    if m is None or m <= 0:
        return None
    counts = all(abs(v - round(v)) < 1e-9 for v in vals)
    if counts and m <= MAX_COUNT_MEAN:
        k = math.floor(line)      # a half-point line: P(X >= k+1)
        if var > m * 1.05:        # overdispersed, which counts usually are
            r = m * m / (var - m)
            p = r / (r + m)
            sf = _nbinom_sf(k, r, p)
            if sf is not None:
                return sf
        return _poisson_sf(k, m)
    return _lognormal_sf(line, m, var)


def _emp_sf(vals, weights, line):
    """Smoothed weighted empirical. Keeps the shape the player actually has.

    A fitted curve is unimodal by construction; a wing who alternates 6 and
    22 is not, and the fit reads him badly in the middle. Each game is
    spread by a narrow kernel so a line sitting just past a cluster is not
    scored at zero."""
    tw = sum(weights)
    if tw <= 0:
        return None
    m, var = moments(vals, weights)
    sd = math.sqrt(var) if var and var > 0 else 1.0
    h = max(0.5, 0.35 * sd)
    acc = 0.0
    for v, w in zip(vals, weights):
        acc += w * 0.5 * math.erfc((line - v) / (h * math.sqrt(2)))
    return max(0.0, min(1.0, acc / tw))


# How fast to stop leaning on the fitted curve as real games accumulate.
SHRINK_GAMES = 25.0


def p_over(league, player_id, stat, line, season_start=None, how="blend",
           before=None):
    """P(stat > line). None when the log is too thin to say anything."""
    vals, weights = series(league, player_id, stat, season_start, before)
    if len(vals) < MIN_GAMES:
        return None
    par = _param_sf(vals, weights, line)
    emp = _emp_sf(vals, weights, line)
    if how == "param":
        return par
    if how == "empirical":
        return emp
    if par is None:
        return emp
    if emp is None:
        return par
    # Trust the log more as it lengthens, the curve more when it is short.
    k = len(vals) / (len(vals) + SHRINK_GAMES)
    return k * emp + (1 - k) * par


def model_prob(league, player_id, stat, line, side="over", season_start=None,
               how="blend", before=None):
    """Probability that the bet as written wins."""
    over = p_over(league, player_id, stat, line, season_start, how, before)
    if over is None:
        return None
    return over if str(side).lower() in ("over", "yes") else 1.0 - over


# ------------------------------------------------------------ joint legs

def joint(league, player_id, legs, draws=4000, season_start=None, seed=0):
    """P(all legs on one player land), by resampling whole games.

    Sampling games rather than each stat on its own keeps the real
    correlation: a night he scores 30 is a night he took a lot of shots."""
    rows = [r for r in S.load_rows(league) if r.get("player_id") == player_id]
    if season_start:
        rows = [r for r in rows if r.get("date", "") >= season_start]
    rows.sort(key=lambda r: r.get("date", ""))
    usable = []
    for r in rows:
        vs = {}
        ok = True
        for stat, _, _ in legs:
            v = _combo(r, stat)
            if v is None:
                ok = False
                break
            vs[stat] = v
        if ok:
            usable.append(vs)
    if len(usable) < MIN_GAMES:
        return None
    n = len(usable)
    weights = [0.5 ** ((n - 1 - i) / HALF_LIFE) for i in range(n)]
    rng = random.Random(seed)
    hits = 0
    for _ in range(draws):
        g = rng.choices(usable, weights=weights, k=1)[0]
        if all((g[stat] > line) == (str(side).lower() in ("over", "yes"))
               for stat, line, side in legs):
            hits += 1
    return hits / draws


def grid(league, player_id, stat_a, stat_b, season_start=None, bins=5):
    """The joint shape of two stats, as the sim screen in the tutorial."""
    rows = [r for r in S.load_rows(league) if r.get("player_id") == player_id]
    pairs = []
    for r in rows:
        a, b = _combo(r, stat_a), _combo(r, stat_b)
        if a is not None and b is not None:
            pairs.append((a, b))
    if len(pairs) < MIN_GAMES:
        return None
    xs = sorted(p[0] for p in pairs)
    ys = sorted(p[1] for p in pairs)

    def edges(v):
        out = []
        for i in range(1, bins):
            out.append(v[int(len(v) * i / bins)])
        return out

    ea, eb = edges(xs), edges(ys)

    def slot(v, e):
        for i, cut in enumerate(e):
            if v <= cut:
                return i
        return len(e)

    cells = [[0] * bins for _ in range(bins)]
    for a, b in pairs:
        cells[slot(a, ea)][slot(b, eb)] += 1
    total = len(pairs)
    return {"a": stat_a, "b": stat_b, "edges_a": ea, "edges_b": eb,
            "cells": cells, "n": total}


# ---------------------------------------------------------------- scoring

def brier(pairs):
    """Mean squared error of a probability against the outcome. Lower wins."""
    if not pairs:
        return None
    return sum((p - o) ** 2 for p, o in pairs) / len(pairs)


def cmd_score(a):
    """Is the model better than the market on the plays that have settled?"""
    L = _load("log")
    picks, graded = L.load_graded()
    rows, rows_ev, skipped = [], [], 0

    # Every settled play's own game is in the logs, so the cutoff is not
    # optional: without it the model is marking its own homework.
    ev_date = {}
    for lg in ("NBA", "NFL", "NHL", "NCAAF", "NCAAB"):
        for r in S.load_rows(lg):
            ev_date.setdefault(r.get("event_id"), r.get("date"))

    def pid_of(pick):
        """picks.csv predates the player_id column; the oddID carries it."""
        pid = pick.get("player_id") or ""
        if pid:
            return pid
        bits = str(pick.get("odd_id") or "").split("-")
        return bits[1] if len(bits) > 2 else ""
    for p, r in graded:
        if r["outcome"] not in ("win", "loss"):
            continue
        ln = p.get("line")
        if ln in ("", None):
            ln = 0.5 if "-yn-" in str(p.get("odd_id")) else None
        if ln is None:
            continue
        try:
            ln = float(ln)
        except ValueError:
            continue
        got = {}
        for how in ("param", "empirical", "blend"):
            got[how] = model_prob(p["league"], pid_of(p),
                                  p["market"], ln, p["side"], how=how,
                                  before=ev_date.get(p["event_id"])
                                  or str(p.get("logged_at", ""))[:10])
        if got["blend"] is None:
            skipped += 1
            continue
        try:
            market = float(p["fair_prob"])
        except (TypeError, ValueError):
            continue
        rows.append((got, market, 1.0 if r["outcome"] == "win" else 0.0,
                     p["league"]))
        rows_ev.append((got, market, 1.0 if r["outcome"] == "win" else 0.0,
                        p["league"], p["event_id"]))

    print(f"{len(rows)} settled plays modelled, {skipped} with too thin a log\n")
    if not rows:
        return 0
    hit = sum(o for _, _, o, _ in rows) / len(rows)
    b_market = brier([(k, o) for _, k, o, _ in rows])
    b_base = brier([(hit, o) for _, _, o, _ in rows])
    print(f"  {'':16s} {'Brier':>8s}   (lower is better)")
    print(f"  {'base rate':16s} {b_base:8.4f}   always guess {hit*100:.1f}%")
    print(f"  {'market devig':16s} {b_market:8.4f}")
    for how in ("param", "empirical", "blend"):
        pairs = [(g[how], o) for g, _, o, _ in rows if g.get(how) is not None]
        if pairs:
            print(f"  {'model: ' + how:16s} {brier(pairs):8.4f}")
    print()
    for how in ("param", "empirical", "blend"):
        better = sum(1 for g, k, o, _ in rows
                     if g.get(how) is not None
                     and (g[how] - o) ** 2 < (k - o) ** 2)
        print(f"  {how:10s} closer than the market on {better} of "
              f"{len(rows)} ({better/len(rows)*100:.0f}%)")
    print()
    import collections
    import random as _r
    byev = collections.defaultdict(list)
    for g, k, o, lg, eid in rows_ev:
        byev[eid].append((g, k, o))
    units = list(byev.values())
    if len(units) > 1:
        rng = _r.Random(1)
        diffs = []
        for _ in range(10000):
            flat = [x for _ in units for x in rng.choice(units)]
            bm = brier([(g["blend"], o) for g, _, o in flat])
            bk = brier([(k, o) for _, k, o in flat])
            diffs.append(bk - bm)
        diffs.sort()
        lo, hi = diffs[250], diffs[9750]
        print(f"  market Brier minus model Brier, resampling whole games:")
        print(f"     95% CI {lo:+.4f} to {hi:+.4f}   "
              f"({'model really is better' if lo > 0 else 'not separable'})")
        print(f"     {len(units)} events, which is the sample that counts")
        print()

    by = {}
    for g, k, o, lg in rows:
        by.setdefault(lg, []).append((g, k, o))
    for lg, items in sorted(by.items(), key=lambda kv: -len(kv[1])):
        bk = brier([(k, o) for _, k, o in items])
        bb = brier([(g["blend"], o) for g, _, o in items])
        print(f"  {lg:8s} n={len(items):4d}  market {bk:.4f}  "
              f"blend {bb:.4f}  -> {'model' if bb < bk else 'market'}")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    pr = sub.add_parser("prob")
    pr.add_argument("--league", required=True)
    pr.add_argument("--player", required=True)
    pr.add_argument("--stat", required=True)
    pr.add_argument("--line", type=float, required=True)
    pr.add_argument("--side", default="over")
    g = sub.add_parser("grid")
    g.add_argument("--league", required=True)
    g.add_argument("--player", required=True)
    g.add_argument("--stats", required=True)
    sub.add_parser("score")
    a = ap.parse_args()

    if a.cmd == "prob":
        p = model_prob(a.league.upper(), a.player, a.stat, a.line, a.side)
        print("too thin a log" if p is None else f"{p*100:.1f}%")
    elif a.cmd == "grid":
        sa, sb = [x.strip() for x in a.stats.split(",")[:2]]
        out = grid(a.league.upper(), a.player, sa, sb)
        if not out:
            print("too thin a log")
            return 1
        print(f'{sa} down, {sb} across, {out["n"]} games')
        for row in out["cells"]:
            print("   " + " ".join(f"{c/out['n']*100:5.1f}" for c in row))
    else:
        return cmd_score(a)
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
