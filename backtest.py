"""
backtest.py -- score every projection against what actually happened.

Walk-forward, on the board's own settled picks. For each pick, every
estimator is asked what it would have said using ONLY games played before
that bet went in, and scored against the stat the player actually recorded.

Four estimators:

  the line      the number the book posted. This is the bar. A projection
                that cannot beat the line as an estimate cannot tell you
                the line is wrong.
  trailing      a recency-weighted average of his own recent games. No
                matchup term, no opponent, nothing clever.
  project.py    trailing baseline x what this defence concedes to his
                position group.
  volume.py     snaps x targets per snap x catch rate x defence completion
                rate allowed (receptions only).

Two separate questions, and they do not have the same answer:

  ACCURACY    mean absolute error against the real outcome. Measured over
              every scored pick, so it converges reasonably fast.
  AGREEMENT   when a projection points the same way as the bet, does the
              bet win more? Measured over bets, in units, so it converges
              slowly and a nice-looking split is usually noise. The
              standard error on n bets at roughly even money is about
              1/sqrt(n) -- printed next to it, because a spread smaller
              than that is not a finding.

    python3 backtest.py                 all mapped markets
    python3 backtest.py --receptions    receptions only, all four estimators
"""

import csv
import statistics
import sys
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))

PICKS = HERE / "data" / "picks.csv"
RESULTS = HERE / "data" / "results.csv"

# Only markets that map to a box-score column can be scored this way.
# Binary props (anytime TD, to-record-an-interception) are excluded and
# that exclusion is reported, not hidden.
MARKETS = {
    "receiving_receptions", "receiving_yards", "rushing_yards",
    "rushing_attempts", "passing_yards", "passing_attempts",
    "passing_touchdowns", "passing_interceptions",
}


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def load_bets(market=None):
    import stats
    res = {}
    for r in csv.DictReader(open(RESULTS)):
        res[(r["event_id"], r["odd_id"], r["venue"])] = r["outcome"]
    box = {}
    for r in stats.load_rows("NFL"):
        box.setdefault(r.get("player_id"), []).append(r)
    for v in box.values():
        v.sort(key=lambda r: r.get("date", ""))

    best, skipped = {}, {"unmapped": 0, "no_box": 0}
    for r in csv.DictReader(open(PICKS)):
        if r["league"] != "NFL" or "2-sided" not in (r.get("ref") or ""):
            continue
        if r["market"] not in (MARKETS if market is None else {market}):
            skipped["unmapped"] += 1
            continue
        if not r.get("line"):
            skipped["unmapped"] += 1
            continue
        if res.get((r["event_id"], r["odd_id"], r["venue"])) not in (
                "win", "loss", "push"):
            continue
        k = (r["event_id"], r["odd_id"])
        o = res[(r["event_id"], r["odd_id"], r["venue"])]
        if k not in best or float(r["price"]) > float(best[k][0]["price"]):
            best[k] = (r, o)
    return best, box, skipped


def trailing(box, pid, stat, before, last=10, half_life=8.0):
    rows = [x for x in box.get(pid, []) if (x.get("date") or "")[:10] < before]
    vals = [_f(x.get(stat)) for x in rows]
    vals = [v for v in vals if v is not None]
    if len(vals) < 3:
        return None
    t = vals[-last:]
    n = len(t)
    w = [0.5 ** ((n - 1 - i) / half_life) for i in range(n)]
    return sum(v * wi for v, wi in zip(t, w)) / sum(w)


def profit(price, outcome):
    if outcome == "push":
        return 0.0
    if outcome == "win":
        return price / 100 if price > 0 else 100 / abs(price)
    return -1.0


def run(only_receptions=False):
    import project
    market = "receiving_receptions" if only_receptions else None
    best, box, skipped = load_bets(market)
    vol = None
    if only_receptions:
        import volume as vol

    rows = []
    for r, o in best.values():
        stat, pid, cut = r["market"], r["player_id"], r["logged_at"][:10]
        later = [x for x in box.get(pid, [])
                 if (x.get("date") or "")[:10] >= cut and _f(x.get(stat)) is not None]
        if not later:
            skipped["no_box"] += 1
            continue
        actual = _f(later[0].get(stat))
        opp = r["matchup"].split()[-1] if r.get("matchup") else ""
        pj = project.project_any("NFL", pid, stat, opp, before=cut)
        tr = trailing(box, pid, stat, cut)
        if not pj or tr is None:
            continue
        row = dict(stat=stat, line=_f(r["line"]), actual=actual,
                   proj=pj["projection"], trail=tr, side=r["side"],
                   outcome=o, price=_f(r["price"]))
        if vol:
            v = vol.project_receptions(pid, opp, before=cut)
            if not v:
                continue
            row["vol"] = v["projection"]
        rows.append(row)

    if not rows:
        print("nothing scored")
        return
    print(f"scored {len(rows)} settled picks   "
          f"(skipped: {skipped['unmapped']} unmapped markets, "
          f"{skipped['no_box']} with no box score)\n")

    keys = [("line", "the line"), ("trail", "trailing avg"),
            ("proj", "project.py")]
    if vol:
        keys.insert(1, ("vol", "volume.py"))
    print("ACCURACY vs the actual outcome")
    print(f"  {'estimator':<16}{'MAE':>9}{'RMSE':>9}")
    for k, lbl in sorted(keys, key=lambda kv: statistics.fmean(
            abs(x[kv[0]] - x["actual"]) for x in rows)):
        mae = statistics.fmean(abs(x[k] - x["actual"]) for x in rows)
        rmse = statistics.fmean((x[k] - x["actual"]) ** 2 for x in rows) ** 0.5
        print(f"  {lbl:<16}{mae:>9.4f}{rmse:>9.4f}")

    if not only_receptions:
        fam = {}
        for x in rows:
            fam.setdefault(x["stat"], []).append(x)
        print(f"\n  by market  {'':<14}{'n':>5}{'line':>9}{'proj':>9}{'trail':>9}")
        for k, v in sorted(fam.items(), key=lambda a: -len(a[1])):
            if len(v) < 25:
                continue
            f = lambda key: statistics.fmean(abs(y[key] - y["actual"]) for y in v)
            print(f"  {k:<24}{len(v):>5}{f('line'):>9.3f}"
                  f"{f('proj'):>9.3f}{f('trail'):>9.3f}")

    print("\nAGREEMENT -- does pointing the same way as the bet predict a win?")
    for k, lbl in keys[1:] if vol else keys[2:]:
        s_ag = [x for x in rows
                if (x[k] > x["line"]) == (x["side"] in ("over", "yes"))]
        s_ag2 = [x for x in rows
                 if (x[k] > x["line"]) != (x["side"] in ("over", "yes"))]
        print(f"\n  {lbl}")
        for sub, name in ((s_ag, "agrees"), (s_ag2, "against")):
            if len(sub) < 20:
                continue
            u = sum(profit(x["price"], x["outcome"]) for x in sub)
            w = sum(1 for x in sub if x["outcome"] == "win")
            se = 100 / len(sub) ** 0.5
            print(f"    {name:<9} n={len(sub):<5} win {100*w/len(sub):4.1f}%   "
                  f"ROI {100*u/len(sub):+5.1f}%   (+/- {se:.1f} one s.e.)")


if __name__ == "__main__":
    run(only_receptions="--receptions" in sys.argv)
