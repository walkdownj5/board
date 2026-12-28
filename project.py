#!/usr/bin/env python3
"""
project.py -- what should this player do against THIS defence?

Not a price comparison. The board's other half asks whether one book
disagrees with another; this asks whether the number itself is soft. A
receiver who works the short middle against a defence that bleeds the short
middle should be projected above his own average, and if the posted line is
sitting on that average it is a bad line regardless of what any other book
says about it.

    project.py build                       crunch the play-by-play
    project.py player --name "Jakobi Meyers" --opp TEN
    project.py line   --name "..." --opp TEN --stat receiving_yards --line 48.5

Method. Every target is placed in a zone by where it went: short or deep
(ten air yards), middle or outside. A player gets a zone mix -- the share of
his targets in each -- and a defence gets an allowance, the receiving yards
it gives up per game in each zone against the role the player plays. The
projection is his own recency-weighted baseline, scaled by his zone mix
weighted against that defence's allowance relative to the league.

What this is not: nflverse publishes no alignment data, so there is no true
slot rate here. Short middle targets are the closest honest proxy. A
receiver who lines up in the slot and runs seam routes will look like a
deep-middle player, which is correct about where the ball goes and wrong
about where he stood.
"""

import argparse
import csv
import gzip
import io
import math
import statistics
import sys
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).parent
LOGS = HERE / "data" / "logs"

DEEP = 10.0           # air yards; the short/deep split the tape would use
HALF_LIFE = 6.0       # games; a receiver's role changes faster than a season
MIN_GAMES = 4
ZONES = ("short_mid", "short_out", "deep_mid", "deep_out")

PLAYER_COLS = (["date", "game_id", "season", "week", "player_id", "player",
                "team", "opp", "role", "targets", "rec", "rec_yards",
                "air_yards"] + [f"t_{z}" for z in ZONES]
               + [f"y_{z}" for z in ZONES])
DEF_COLS = (["season", "defense", "role", "games", "rec_yards_pg"]
            + [f"y_{z}_pg" for z in ZONES])


def _f(v, d=None):
    try:
        return float(v)
    except (TypeError, ValueError):
        return d


def zone_of(air, loc):
    deep = (air or 0) >= DEEP
    mid = str(loc or "").lower() == "middle"
    return f"{'deep' if deep else 'short'}_{'mid' if mid else 'out'}"


def build(seasons):
    """Per player-game receiving by zone, and what each defence allows."""
    sys.path.insert(0, str(HERE))
    import nflrz
    names, positions = nflrz.name_map()

    rows, season_use, meta = {}, {}, {}
    for season in seasons:
        src = nflrz.fetch(nflrz.PBP.format(season=season),
                          nflrz.CACHE / f"pbp_{season}.csv.gz")
        print(f"  {season}: reading {src.name}", file=sys.stderr)
        with gzip.open(src, "rt", newline="", encoding="utf-8",
                       errors="replace") as fh:
            for p in csv.DictReader(fh):
                if _f(p.get("pass_attempt"), 0) != 1:
                    continue
                pid = (p.get("receiver_player_id") or "").strip()
                gid, off, dfn = p.get("game_id"), p.get("posteam"), p.get("defteam")
                if not (pid and gid and off and dfn):
                    continue
                sn = str(p.get("season") or season)
                meta.setdefault(gid, (str(p.get("game_date") or "")[:10], sn,
                                      p.get("week"), p.get("home_team")))
                k2 = (sn, off, pid)
                prev = season_use.get(k2, (positions.get(pid, ""), 0))
                season_use[k2] = (prev[0], prev[1] + 1)

                r = rows.get((gid, pid))
                if r is None:
                    r = rows[(gid, pid)] = {
                        "targets": 0, "rec": 0, "rec_yards": 0.0,
                        "air_yards": 0.0, "team": off, "opp": dfn, "season": sn}
                    for z in ZONES:
                        r[f"t_{z}"] = 0
                        r[f"y_{z}"] = 0.0
                air = _f(p.get("air_yards"), 0.0)
                z = zone_of(air, p.get("pass_location"))
                r["targets"] += 1
                r["air_yards"] += air
                r[f"t_{z}"] += 1
                if _f(p.get("complete_pass"), 0) == 1:
                    y = _f(p.get("yards_gained"), 0.0) or 0.0
                    r["rec"] += 1
                    r["rec_yards"] += y
                    r[f"y_{z}"] += y

    slots = nflrz.depth_slots(season_use)
    out = []
    for (gid, pid), r in rows.items():
        date, sn, week, home = meta.get(gid, ("", "", "", ""))
        rec = {"date": date, "game_id": gid, "season": sn, "week": week,
               "player_id": pid, "player": names.get(pid, pid),
               "team": r["team"], "opp": r["opp"],
               "role": slots.get((r["season"], r["team"], pid),
                                 positions.get(pid, "") or "OTH"),
               "targets": r["targets"], "rec": r["rec"],
               "rec_yards": round(r["rec_yards"], 1),
               "air_yards": round(r["air_yards"], 1)}
        for z in ZONES:
            rec[f"t_{z}"] = r[f"t_{z}"]
            rec[f"y_{z}"] = round(r[f"y_{z}"], 1)
        out.append(rec)
    out.sort(key=lambda r: (r["date"], r["game_id"], -r["rec_yards"]))

    # what each defence gives up, per game, by role and by zone
    agg = defaultdict(lambda: defaultdict(float))
    games = defaultdict(set)
    for r in out:
        k = (r["season"], r["opp"], r["role"])
        games[k].add(r["game_id"])
        agg[k]["rec_yards"] += r["rec_yards"]
        for z in ZONES:
            agg[k][z] += r[f"y_{z}"]
    defrows = []
    for k, v in agg.items():
        sn, dfn, role = k
        g = len(games[k]) or 1
        row = {"season": sn, "defense": dfn, "role": role, "games": g,
               "rec_yards_pg": round(v["rec_yards"] / g, 2)}
        for z in ZONES:
            row[f"y_{z}_pg"] = round(v[z] / g, 2)
        defrows.append(row)
    defrows.sort(key=lambda r: (r["season"], r["role"], -r["rec_yards_pg"]))
    return out, defrows


def _write(path, cols, rows):
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    for r in rows:
        w.writerow(r)
    with gzip.open(path, "wt", newline="", encoding="utf-8") as fh:
        fh.write(buf.getvalue())
    return path


def save(rows, defrows):
    LOGS.mkdir(parents=True, exist_ok=True)
    _write(LOGS / "NFL_recv.csv.gz", PLAYER_COLS, rows)
    _write(LOGS / "NFL_recv_def.csv.gz", DEF_COLS, defrows)


_CACHE = {}


def load(name, cols):
    if name in _CACHE:
        return _CACHE[name]
    p = LOGS / name
    if not p.exists():
        _CACHE[name] = []
        return []
    with gzip.open(p, "rt", newline="", encoding="utf-8") as fh:
        _CACHE[name] = [dict(r) for r in csv.DictReader(fh)]
    return _CACHE[name]


def _norm(n):
    import re
    n = str(n).lower().replace(".", "").replace("'", "").replace("-", " ")
    n = re.sub(r"\s+(jr|sr|ii|iii|iv|v)$", "", n.strip())
    return re.sub(r"\s+", " ", n)


def games_for(name):
    want = _norm(name)
    g = [r for r in load("NFL_recv.csv.gz", PLAYER_COLS)
         if _norm(r.get("player", "")) == want]
    g.sort(key=lambda r: r.get("date", ""))
    return g


def league_average(season, role):
    rows = [r for r in load("NFL_recv_def.csv.gz", DEF_COLS)
            if r["season"] == str(season) and r["role"] == role]
    if not rows:
        return None
    out = {"rec_yards_pg": statistics.fmean(float(r["rec_yards_pg"]) for r in rows)}
    for z in ZONES:
        out[f"y_{z}_pg"] = statistics.fmean(float(r[f"y_{z}_pg"]) for r in rows)
    out["n_defenses"] = len(rows)
    return out


def defense_row(season, opp, role):
    for r in load("NFL_recv_def.csv.gz", DEF_COLS):
        if (r["season"] == str(season) and r["defense"] == opp
                and r["role"] == role):
            return r
    return None


def project(name, opp, last=6):
    """Expected receiving yards against this defence, and why."""
    g = games_for(name)
    if len(g) < MIN_GAMES:
        return None
    tail = g[-last:]
    n = len(tail)
    w = [0.5 ** ((n - 1 - i) / HALF_LIFE) for i in range(n)]
    tw = sum(w)
    baseline = sum(float(r["rec_yards"]) * wi for r, wi in zip(tail, w)) / tw

    # where this player's targets actually go
    mix, total_t = {}, 0.0
    for z in ZONES:
        s = sum(float(r[f"t_{z}"]) * wi for r, wi in zip(tail, w))
        mix[z] = s
        total_t += s
    if total_t <= 0:
        return None
    for z in ZONES:
        mix[z] /= total_t

    role = tail[-1]["role"]
    season = tail[-1]["season"]
    d = defense_row(season, opp, role)
    lg = league_average(season, role)
    if not (d and lg):
        return None

    # weight the defence's weakness by where this player works
    mult, detail = 0.0, []
    for z in ZONES:
        allowed = float(d[f"y_{z}_pg"])
        avg = lg[f"y_{z}_pg"]
        ratio = (allowed / avg) if avg > 0 else 1.0
        ratio = max(0.5, min(1.8, ratio))        # one game cannot double a role
        mult += mix[z] * ratio
        detail.append({"zone": z, "share": round(mix[z], 3),
                       "allowed_pg": round(allowed, 1),
                       "league_pg": round(avg, 1), "ratio": round(ratio, 2)})
    detail.sort(key=lambda x: -x["share"])

    # where this defence ranks against the role, for context
    peers = sorted((float(r["rec_yards_pg"]), r["defense"])
                   for r in load("NFL_recv_def.csv.gz", DEF_COLS)
                   if r["season"] == str(season) and r["role"] == role)
    peers.reverse()
    rank = next((i + 1 for i, (_, t) in enumerate(peers) if t == opp), None)

    return {"player": tail[-1]["player"], "role": role, "opp": opp,
            "games": n, "baseline": round(baseline, 1),
            "multiplier": round(mult, 3),
            "projection": round(baseline * mult, 1),
            "rank": rank, "of_defenses": len(peers),
            "allowed_pg": float(d["rec_yards_pg"]),
            "league_pg": round(lg["rec_yards_pg"], 1),
            "zones": detail}


# ---------------------------------------------------------- every league

def _stats():
    sys.path.insert(0, str(HERE))
    import stats
    return stats


def project_any(league, player_id, stat, opp, last=10, half_life=8.0,
                before=None):
    """The same question for any league the box scores cover.

    Baseline from the player's own recent games, scaled by what this
    defence concedes in that stat to his position against what the league
    concedes. No zone detail outside the NFL -- there is no free
    play-by-play for the others -- but the shape of the read is the same:
    is the number soft for THIS matchup, or is it his average.

    before: a date (YYYY-MM-DD, or any string starting with one). Only games
    played strictly before that day are used, for the player and for the
    defence alike. Live, there is nothing later to exclude and it can be left
    off. In a backtest it is the whole point -- without it this function
    reads the game it is being asked to predict, and every result it
    produces is worthless."""
    S = _stats()
    league = league.upper()
    rows = [r for r in S.load_rows(league) if r.get("player_id") == player_id]
    if before:
        cut = str(before)[:10]
        rows = [r for r in rows if r.get("date", "")[:10] < cut]
    rows.sort(key=lambda r: r.get("date", ""))
    vals = []
    for r in rows:
        v = r.get(stat)
        if v in (None, "") and "+" in stat:
            parts = [r.get(x.strip()) for x in stat.split("+")]
            if all(x not in (None, "") for x in parts):
                try:
                    v = sum(float(x) for x in parts)
                except ValueError:
                    v = None
        if v not in (None, ""):
            try:
                vals.append(float(v))
            except ValueError:
                pass
    if len(vals) < MIN_GAMES:
        return None
    tail = vals[-last:]
    n = len(tail)
    w = [0.5 ** ((n - 1 - i) / half_life) for i in range(n)]
    baseline = sum(v * wi for v, wi in zip(tail, w)) / sum(w)

    pos = S.bucket(S.positions(league).get(player_id, ""), league)
    if not pos:
        return None
    table = S.position_defense(league, stat, before=before)
    cell = table.get((opp, pos))
    if not cell:
        return None
    peers = [c["per_game"] for (o, pp), c in table.items() if pp == pos]
    if not peers:
        return None
    league_avg = statistics.fmean(peers)
    ratio = (cell["per_game"] / league_avg) if league_avg > 0 else 1.0
    ratio = max(0.6, min(1.6, ratio))

    name = rows[-1].get("player", player_id)
    return {"player": name, "league": league, "stat": stat, "role": pos,
            "opp": opp, "games": n, "baseline": round(baseline, 2),
            "multiplier": round(ratio, 3),
            "projection": round(baseline * ratio, 2),
            "allowed_pg": cell["per_game"], "league_pg": round(league_avg, 2),
            "rank": cell["rank"], "of_defenses": cell["of_teams"]}


def verdict(proj, line):
    """Is the posted number soft, or sitting on his average?"""
    if not proj or line is None:
        return None
    edge = proj["projection"] - line
    rel = edge / line if line else 0.0
    if rel >= 0.12:
        call = "line is soft"
    elif rel <= -0.12:
        call = "line is rich"
    else:
        call = "line sits on the projection -- no value either way"
    return {"line": line, "projection": proj["projection"],
            "edge_yards": round(edge, 1), "edge_pct": round(rel * 100, 1),
            "call": call}


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("--seasons", default="2025,2026")
    pl = sub.add_parser("player")
    pl.add_argument("--name", required=True)
    pl.add_argument("--opp", required=True)
    ln = sub.add_parser("line")
    ln.add_argument("--name", required=True)
    ln.add_argument("--opp", required=True)
    ln.add_argument("--line", type=float, required=True)
    an = sub.add_parser("any", help="any league, from the box scores")
    an.add_argument("--league", required=True)
    an.add_argument("--player", required=True, help="playerID from the feed")
    an.add_argument("--stat", required=True)
    an.add_argument("--opp", required=True)
    an.add_argument("--line", type=float)
    a = ap.parse_args()

    if a.cmd == "build":
        rows, defrows = build([x.strip() for x in a.seasons.split(",") if x.strip()])
        save(rows, defrows)
        print(f"{len(rows)} receiver-games, {len(defrows)} defence-role rows "
              f"-> {LOGS}")
        return 0

    if a.cmd == "any":
        p = project_any(a.league, a.player, a.stat, a.opp.upper())
        if not p:
            print("not enough on file for that player, stat or defence")
            return 1
        print(f'{p["player"]}  ({p["role"]}, {p["league"]})  vs {p["opp"]}  '
              f'-- {p["stat"]}\n')
        print(f'  baseline over last {p["games"]}     {p["baseline"]:.2f}')
        print(f'  matchup multiplier       x{p["multiplier"]:.2f}')
        print(f'  projection               {p["projection"]:.2f}')
        print(f'  {p["opp"]} allows {p["allowed_pg"]:.1f} a game to {p["role"]}s '
              f'(league {p["league_pg"]:.1f}, rank {p["rank"]} of {p["of_defenses"]})')
        if a.line is not None:
            v = verdict(p, a.line)
            print(f'\n  posted line {v["line"]:.1f}  ->  {v["edge_yards"]:+.2f} '
                  f'({v["edge_pct"]:+.0f}%)   {v["call"]}')
        return 0

    p = project(a.name, a.opp.upper())
    if not p:
        print("not enough on file for that player, or no data for that defence")
        return 1
    print(f'{p["player"]}  ({p["role"]})  vs {p["opp"]}\n')
    print(f'  baseline over last {p["games"]}      {p["baseline"]:.1f} yards')
    print(f'  matchup multiplier        x{p["multiplier"]:.2f}')
    print(f'  projection                {p["projection"]:.1f} yards')
    print(f'  {p["opp"]} allows {p["allowed_pg"]:.1f} a game to {p["role"]}s '
          f'(league {p["league_pg"]:.1f}, rank {p["rank"]} of {p["of_defenses"]})\n')
    print(f'  {"zone":11s} {"his share":>10s} {"they allow":>11s} {"league":>8s} {"ratio":>7s}')
    for z in p["zones"]:
        print(f'  {z["zone"]:11s} {z["share"]*100:9.0f}% {z["allowed_pg"]:11.1f} '
              f'{z["league_pg"]:8.1f} {z["ratio"]:7.2f}')
    if a.cmd == "line":
        v = verdict(p, a.line)
        print(f'\n  posted line {v["line"]:.1f}  ->  {v["edge_yards"]:+.1f} yards '
              f'({v["edge_pct"]:+.0f}%)   {v["call"]}')
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
