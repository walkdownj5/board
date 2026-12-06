#!/usr/bin/env python3
"""
calib.py -- does a better devig actually price these bets better?

Proportional devig, pa/(pa+pb), assumes a book spreads its vig evenly over
both sides. Books don't: they load it onto the longshot. So proportional
devig hands the longshot a fair probability that is too high, and the model
buys longshots it should pass on. Today's settled plays show exactly that
shape -- claimed 29.6% on the 25-33% bucket and hit 19.2%, claimed 54.6% on
the 50-75% bucket and hit 80.5%.

This re-prices every settled play from the reference's two-sided odds under
three methods and scores them against what actually happened.

    calib.py run              re-price and report
    calib.py run --save out.json

The odds are read back now rather than at log time, so they are closing-ish
rather than the exact prices the scanner saw. Good enough to rank methods,
not a substitute for a forward test.
"""

import argparse
import collections
import importlib.util
import json
import math
import statistics
import sys
from pathlib import Path

HERE = Path(__file__).parent


def _load(name):
    spec = importlib.util.spec_from_file_location(name, HERE / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


E = _load("edge")
L = _load("log")

REFERENCES = getattr(E, "REFERENCES", ["pinnacle", "circa"])


# ----------------------------------------------------------------- the devigs

def devig_proportional(pa, pb):
    """What the board does now. Vig split in proportion to each side."""
    t = pa + pb
    return pa / t if t > 0 else None


def devig_power(pa, pb, tol=1e-10):
    """Find k with pa^k + pb^k = 1, return pa^k.

    Raising both to a power pulls the favourite up and the longshot down,
    which is the direction a book's vig actually leans."""
    if not (0 < pa < 1 and 0 < pb < 1):
        return None
    lo, hi = 0.2, 6.0
    for _ in range(200):
        k = (lo + hi) / 2
        s = pa ** k + pb ** k
        if abs(s - 1.0) < tol:
            break
        # s falls as k rises
        if s > 1.0:
            lo = k
        else:
            hi = k
    return pa ** k


def devig_shin(pa, pb, tol=1e-12):
    """Shin's method: solve for the share of money that is informed.

    Models the book as protecting itself against insiders, which is why it
    charges the longshot more. z is that insider share."""
    s = pa + pb
    if s <= 0 or not (0 < pa < 1 and 0 < pb < 1):
        return None

    def shin_p(p, z):
        root = z * z + 4 * (1 - z) * p * p / s
        if root < 0:
            return None
        return (math.sqrt(root) - z) / (2 * (1 - z))

    lo, hi = 0.0, 0.99
    for _ in range(300):
        z = (lo + hi) / 2
        a, b = shin_p(pa, z), shin_p(pb, z)
        if a is None or b is None:
            return None
        tot = a + b
        if abs(tot - 1.0) < tol:
            break
        if tot > 1.0:
            lo = z
        else:
            hi = z
    out = shin_p(pa, z)
    return out


METHODS = {"proportional": devig_proportional,
           "power": devig_power,
           "shin": devig_shin}


# ------------------------------------------------------------------- plumbing

def opposite(odd_id):
    """The other side of the same market."""
    for a, b in (("-over", "-under"), ("-under", "-over"),
                 ("-yes", "-no"), ("-no", "-yes")):
        if odd_id.endswith(a):
            return odd_id[: -len(a)] + b
    return None


def ref_pair(ev, odd_id):
    """(this side, other side) at the first reference that prices both."""
    odds = ev.get("odds") or {}
    other = opposite(odd_id)
    if not other:
        return None, None
    for ref in REFERENCES:
        a = ((odds.get(odd_id) or {}).get("byBookmaker") or {}).get(ref) or {}
        b = ((odds.get(other) or {}).get("byBookmaker") or {}).get(ref) or {}
        if a.get("odds") and b.get("odds"):
            # Only compare like with like: the same line on both sides.
            la, lb = a.get("overUnder"), b.get("overUnder")
            if la and lb and str(la) != str(lb):
                continue
            return a["odds"], b["odds"]
    return None, None


def all_book_pairs(ev, odd_id, exclude=None, line=None):
    """Every book that prices both sides, devigged. The reference is one
    opinion; thirty books are a market."""
    odds = ev.get("odds") or {}
    other = opposite(odd_id)
    if not other:
        return []
    a_books = (odds.get(odd_id) or {}).get("byBookmaker") or {}
    b_books = (odds.get(other) or {}).get("byBookmaker") or {}
    out = []
    for book, a in a_books.items():
        if exclude and book == exclude:
            continue
        b = b_books.get(book)
        if not (isinstance(a, dict) and isinstance(b, dict)):
            continue
        if not (a.get("odds") and b.get("odds")):
            continue
        la, lb = a.get("overUnder"), b.get("overUnder")
        if la and lb and str(la) != str(lb):
            continue
        # A book quoting 22.5 says nothing about a bet at 24.5.
        if line not in (None, "") and str(la or "") != str(line):
            continue
        pa, pb = E.implied(a["odds"]), E.implied(b["odds"])
        t = pa + pb
        if t > 0:
            out.append(pa / t)
    return out


def cmd_sources(a):
    """Score the ways of pricing a bet against what actually happened.

    The question is not which devig formula is right. It is whether beating
    one reference book means anything when you picked the best of thirty
    quotes -- selecting the most generous of many noisy prices finds upward
    noise whether or not there is an edge in it."""
    key = E.read_key(a.key)
    picks, graded = L.load_graded()
    by_event = collections.defaultdict(list)
    for p, r in graded:
        if r["outcome"] in ("win", "loss"):
            by_event[p["event_id"]].append((p, r))

    rows, missing = [], 0
    for eid, items in by_event.items():
        try:
            payload = E.api(key, eventID=eid)
        except RuntimeError as e:
            print(f"  {eid}: {e}", file=sys.stderr)
            missing += len(items)
            continue
        evs = payload.get("data") or []
        if not evs:
            missing += len(items)
            continue
        ev = evs[0]
        odds = ev.get("odds") or {}
        for p, r in items:
            odd = odds.get(p["odd_id"]) or {}
            logged = None
            try:
                logged = float(p["fair_prob"])
            except (TypeError, ValueError):
                pass
            # consensus of every other book, leaving out the one we bet
            peers = all_book_pairs(ev, p["odd_id"], exclude=p["venue"],
                                   line=p.get("line") or None)
            # Pinnacle from the SAME refetched payload, so all three
            # references are quoted at the same moment. Comparing a live
            # logged price against two closing ones flatters the closing
            # ones for no reason but the clock.
            pin_now = None
            for ref in REFERENCES:
                oa, ob = ref_pair(ev, p["odd_id"])
                if oa and ob:
                    pa, pb = E.implied(oa), E.implied(ob)
                    if pa + pb > 0:
                        pin_now = pa / (pa + pb)
                    break
            peers.sort()
            consensus = peers[len(peers) // 2] if peers else None
            ff = odd.get("fairOdds")
            sgo = E.implied(ff) if ff else None
            rows.append({
                "pick": p,
                "outcome": 1.0 if r["outcome"] == "win" else 0.0,
                "event_id": eid, "league": p["league"], "books": len(peers),
                "pinnacle": logged, "pinnacle_now": pin_now,
                "consensus": consensus, "sgo_fair": sgo,
            })

    print(f"{len(rows)} scored, {missing} unavailable\n")
    if not rows:
        return 1

    def brier(name):
        pairs = [(r[name], r["outcome"]) for r in rows if r.get(name) is not None]
        if not pairs:
            return None, 0
        return sum((p - o) ** 2 for p, o in pairs) / len(pairs), len(pairs)

    base = sum(r["outcome"] for r in rows) / len(rows)
    bb = sum((base - r["outcome"]) ** 2 for r in rows) / len(rows)
    print(f"  {'base rate':24s} {bb:.4f}   always guess {base*100:.1f}%")
    for name in ("pinnacle", "pinnacle_now", "consensus", "sgo_fair"):
        b, n = brier(name)
        if b is not None:
            pairs = [r for r in rows if r.get(name) is not None]
            claim = sum(r[name] for r in pairs) / len(pairs)
            hit = sum(r["outcome"] for r in pairs) / len(pairs)
            print(f"  {name:24s} {b:.4f}   n={n:4d}  claimed "
                  f"{claim*100:4.1f}%  hit {hit*100:4.1f}%")

    # --- what if the reference had been the market instead of one book?
    print("\n  counterfactual: which bets each reference would have made")
    print("  (same plays, same prices; only the fair probability changes)\n")
    L2 = L
    picks_by = {}
    for pk, rr in graded:
        picks_by[(pk["event_id"], pk["odd_id"], pk["venue"])] = (pk, rr)

    for name in ("pinnacle", "pinnacle_now", "consensus", "sgo_fair"):
        kept, seen_bets = [], set()
        for r in rows:
            fp = r.get(name)
            pk = r.get("pick")
            if fp is None or pk is None:
                continue
            try:
                pay = 1 + L2.profit(pk["price"])
            except Exception:
                continue
            if (fp * pay - 1) * 100 < a.min_ev:
                continue
            key = (pk["event_id"], pk["odd_id"])
            if key in seen_bets:        # count a bet once, not once per scan
                continue
            seen_bets.add(key)
            stake = float(pk["stake"])
            net = stake * L2.profit(pk["price"]) if r["outcome"] else -stake
            kept.append((net, stake, r["outcome"]))
        if not kept:
            print(f"    {name:12s} would have bet nothing")
            continue
        n = len(kept)
        pnl = sum(x[0] for x in kept)
        st = sum(x[1] for x in kept)
        w = sum(1 for x in kept if x[2])
        print(f"    {name:12s} {n:4d} bets  {w}-{n-w}  {w/n*100:4.1f}%  "
              f"P&L {pnl:+9.2f}  ROI {pnl/st*100:+6.1f}%")

    print("\n  by how many books quoted both sides:")
    for lo, hi in ((0, 3), (3, 8), (8, 15), (15, 99)):
        sub = [r for r in rows if lo <= r["books"] < hi
               and r["pinnacle"] is not None]
        if len(sub) < 20:
            continue
        bp = sum((r["pinnacle"] - r["outcome"]) ** 2 for r in sub) / len(sub)
        cl = sum(r["pinnacle"] for r in sub) / len(sub)
        hitr = sum(r["outcome"] for r in sub) / len(sub)
        print(f"    {lo}-{hi if hi < 99 else '+'} books  n={len(sub):4d}  "
              f"pinnacle claimed {cl*100:4.1f}%  hit {hitr*100:4.1f}%  "
              f"Brier {bp:.4f}")
    return 0


def summarise(rows, label):
    if not rows:
        print(f"{label:30s} nothing to score")
        return None
    n = len(rows)
    staked = sum(r["stake"] for r in rows)
    pnl = sum(r["net"] for r in rows)
    rets = [r["net"] / r["stake"] for r in rows]
    se = statistics.pstdev(rets) / math.sqrt(n) * 100 if n > 1 else 0.0
    hit = sum(r["won"] for r in rows) / n * 100
    claimed = sum(r["fair"] for r in rows) / n * 100
    roi = pnl / staked * 100
    print(f"{label:30s} n={n:4d}  hit {hit:5.1f}%  claimed {claimed:5.1f}%  "
          f"ROI {roi:+6.1f}% +/- {se:4.1f}  P&L {pnl:+8.2f}")
    return dict(n=n, hit=hit, claimed=claimed, roi=roi, se=se, pnl=pnl)


def bootstrap_ci(rows, n=20000, seed=1):
    """95% interval, resampling whole games rather than single plays.

    Plays inside one game share a game script, a pace and a referee, so they
    are nothing like independent. Treating them as independent made 507
    plays across 7 events look like 507 observations and produced error bars
    about seven times too tight."""
    import random
    rng = random.Random(seed)
    byev = collections.defaultdict(list)
    for r in rows:
        byev[r["event_id"]].append(r)
    units = list(byev.values())
    if len(units) < 2:
        return None, None
    out = []
    for _ in range(n):
        flat = [r for _ in units for r in rng.choice(units)]
        sk = sum(x["stake"] for x in flat)
        if sk:
            out.append(sum(x["net"] for x in flat) / sk * 100)
    out.sort()
    return out[int(.025 * len(out))], out[int(.975 * len(out))]


def cmd_forward(a):
    """Score the shadow prices logged on each pick. No refetch, no guessing
    at what the odds were -- these are the numbers the scanner actually saw."""
    picks, graded = L.load_graded()
    cols = {"proportional": "fair_prob", "power": "fair_power", "shin": "fair_shin"}
    rows = []
    for p, r in graded:
        stake = float(p["stake"])
        net = (stake * L.profit(p["price"]) if r["outcome"] == "win"
               else (-stake if r["outcome"] == "loss" else 0.0))
        fair = {}
        for name, col in cols.items():
            v = p.get(col)
            if v not in ("", None):
                try:
                    fair[name] = float(v)
                except ValueError:
                    pass
        rows.append(dict(event_id=p["event_id"], stake=stake, net=net,
                         won=1 if r["outcome"] == "win" else 0,
                         price=p["price"], fair=fair))

    have = [r for r in rows if len(r["fair"]) == 3]
    events = {r["event_id"] for r in rows}
    print(f"{len(rows)} settled plays across {len(events)} events")
    print(f"{len(have)} carry all three shadow prices\n")
    if len(events) < 15:
        print(f"  NOTE: {len(events)} events is far too few to separate the")
        print("  methods. The interval below is the honest one and it will be")
        print("  wide until this has run across a few hundred games.\n")
    if not have:
        print("No shadow prices logged yet -- they start on the next scan.")
        return 0

    print(f"=== what each method would have bet (EV >= {a.min_ev}%) ===")
    for name in cols:
        keep = []
        for r in have:
            fp = r["fair"][name]
            if (fp * (1 + L.profit(r["price"])) - 1) * 100 >= a.min_ev:
                keep.append(r)
        if not keep:
            print(f"  {name:14s} would have bet nothing")
            continue
        sk = sum(x["stake"] for x in keep)
        pnl = sum(x["net"] for x in keep)
        hit = sum(x["won"] for x in keep) / len(keep) * 100
        lo, hi = bootstrap_ci(keep)
        ci = f"  95% CI {lo:+6.1f}% to {hi:+6.1f}%" if lo is not None else ""
        print(f"  {name:14s} n={len(keep):4d}  hit {hit:5.1f}%  "
              f"ROI {pnl/sk*100:+6.1f}%{ci}")

    print("\n  A method only wins here once its interval clears the others.")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["run", "forward", "sources"])
    ap.add_argument("--min-ev", type=float, default=2.0)
    ap.add_argument("--save")
    ap.add_argument("--key")
    a = ap.parse_args()

    if a.cmd == "forward":
        return cmd_forward(a)
    if a.cmd == "sources":
        return cmd_sources(a)

    key = E.read_key(a.key)
    picks, graded = L.load_graded()
    print(f"{len(graded)} settled plays across "
          f"{len({p['event_id'] for p, _ in graded})} events\n")

    by_event = collections.defaultdict(list)
    for p, r in graded:
        by_event[p["event_id"]].append((p, r))

    scored, missing = [], 0
    for eid, items in by_event.items():
        try:
            payload = E.api(key, eventID=eid)
        except RuntimeError as e:
            print(f"  {eid}: {e}", file=sys.stderr)
            missing += len(items)
            continue
        evs = payload.get("data") or []
        if not evs:
            missing += len(items)
            continue
        ev = evs[0]
        for p, r in items:
            oa, ob = ref_pair(ev, p["odd_id"])
            if not (oa and ob):
                missing += 1
                continue
            pa, pb = E.implied(oa), E.implied(ob)
            stake = float(p["stake"])
            net = (stake * L.profit(p["price"]) if r["outcome"] == "win"
                   else (-stake if r["outcome"] == "loss" else 0.0))
            row = dict(stake=stake, net=net,
                       won=1 if r["outcome"] == "win" else 0,
                       price=p["price"], league=p["league"],
                       logged_fair=float(p["fair_prob"]), fair={})
            for name, fn in METHODS.items():
                fp = fn(pa, pb)
                row["fair"][name] = fp
            scored.append(row)

    print(f"re-priced {len(scored)}, could not price {missing}\n")
    if not scored:
        return 1

    out = {}
    print("=== every settled play, re-priced ===")
    for name in METHODS:
        rows = [dict(r, fair=r["fair"][name]) for r in scored
                if r["fair"].get(name) is not None]
        out[name] = {"all": summarise(rows, f"  {name}")}

    print(f"\n=== only what each method would have bet (EV >= {a.min_ev}%) ===")
    for name in METHODS:
        keep = []
        for r in scored:
            fp = r["fair"].get(name)
            if fp is None:
                continue
            ev_pct = (fp * (1 + L.profit(r["price"])) - 1) * 100
            if ev_pct >= a.min_ev:
                keep.append(dict(r, fair=fp))
        out[name]["filtered"] = summarise(keep, f"  {name}")

    print("\n=== calibration by claimed probability ===")
    for name in METHODS:
        print(f"  -- {name}")
        for lo, hi in ((0, .25), (.25, .33), (.33, .40), (.40, .50), (.50, .75), (.75, 1.0)):
            rows = [dict(r, fair=r["fair"][name]) for r in scored
                    if r["fair"].get(name) is not None and lo <= r["fair"][name] < hi]
            if rows:
                summarise(rows, f"     claimed {lo*100:.0f}-{hi*100:.0f}%")

    if a.save:
        Path(a.save).write_text(json.dumps(out, indent=2), encoding="utf-8")
        print(f"\nwrote {a.save}")
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
