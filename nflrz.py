#!/usr/bin/env python3
"""
nflrz.py -- red zone usage for NFL players, from nflverse play-by-play.

The odds feed gives 78 NFL box-score keys and not one of them is a red zone
field. For an anytime-touchdown prop that is the gap that matters: a back
with four carries inside the five is a different bet from a back with eighty
yards between the twenties, and season totals cannot tell them apart.

nflverse publishes play-by-play with yardline_100 and goal_to_go on every
snap, free, so the usage is a groupby away.

    nflrz.py build --seasons 2025,2026     write data/logs/NFL_rz.csv.gz
    nflrz.py show --player "Kyle Pitts"    what we hold for one player

Definitions, which are the ones the tape would give you:
  red zone  -- snap starts inside the opponent's 20
  goal line -- inside the 5, or goal-to-go
Per player per game we keep targets, carries and touchdowns in each, plus
that player's share of his team's red zone work, which is the number that
actually separates a goal-line back from a committee.
"""

import argparse
import csv
import gzip
import io
import os
import sys
import urllib.request
from collections import defaultdict
from pathlib import Path

PBP = ("https://github.com/nflverse/nflverse-data/releases/download/pbp/"
       "play_by_play_{season}.csv.gz")
PLAYERS = ("https://github.com/nflverse/nflverse-data/releases/download/"
           "players/players.csv")

HERE = Path(__file__).parent
LOGS = HERE / "data" / "logs"
CACHE = Path(os.environ.get("NFLRZ_CACHE", "/tmp/nflrz"))

RED_ZONE = 20.0
GOAL_LINE = 5.0

OUT_COLS = ["date", "game_id", "season", "week", "player_id", "player",
            "position", "slot", "team", "opp", "home",
            "rz_targets", "rz_carries", "rz_touches", "rz_tds",
            "gl_targets", "gl_carries", "gl_touches", "gl_tds",
            "of_touches", "tm_rz_plays", "tm_of_plays",
            "rz_share", "of_share"]

# Touchdowns a defence gives up, split by who scored them. This is step one
# of the research path: find the position group a defence cannot cover, then
# look for the player who owns that role.
DEF_COLS = ["season", "defense", "slot", "tds_allowed", "games",
            "per_game", "rank", "of_teams"]


def fetch(url, dest):
    """nflverse is on GitHub releases, which this box can reach."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.stat().st_size > 0:
        return dest
    req = urllib.request.Request(url, headers={"User-Agent": "board/1.0"})
    with urllib.request.urlopen(req, timeout=180) as r, open(dest, "wb") as f:
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)
    return dest


def name_map():
    """gsis id -> (full name, position). Play-by-play abbreviates names and
    carries no position at all."""
    p = fetch(PLAYERS, CACHE / "players.csv")
    names, pos = {}, {}
    with open(p, newline="", encoding="utf-8", errors="replace") as fh:
        for row in csv.DictReader(fh):
            gid = (row.get("gsis_id") or "").strip()
            if not gid:
                continue
            nm = (row.get("display_name") or "").strip()
            if nm:
                names[gid] = nm
            pp = (row.get("position") or "").strip().upper()
            if pp:
                pos[gid] = "SAF" if pp in ("FS", "SS") else pp
    return names, pos


# A defence is beaten by a role, not by a name: WR1 is whoever leads that
# team in targets, and he is a different player on every roster.
SLOT_POS = {"WR": 3, "TE": 2, "RB": 2}


def depth_slots(season_use):
    """(season, team, pid) usage -> that player's slot, e.g. WR1, RB2.

    Ranked on the volume that defines the role: targets for receivers,
    carries for backs."""
    by_group = defaultdict(list)
    for (season, team, pid), (pos, vol) in season_use.items():
        if pos in SLOT_POS:
            by_group[(season, team, pos)].append((vol, pid))
    out = {}
    for (season, team, pos), players in by_group.items():
        players.sort(key=lambda x: (-x[0], x[1]))
        for i, (_, pid) in enumerate(players[: SLOT_POS[pos]], start=1):
            out[(season, team, pid)] = f"{pos}{i}"
    return out


def _f(v, default=None):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def build(seasons):
    names, positions = name_map()
    rows = {}                      # (game_id, pid) -> counters
    team_rz = defaultdict(int)     # (game_id, team) -> red zone plays
    team_of = defaultdict(int)     # (game_id, team) -> plays outside the 20
    season_use = {}                # (season, team, pid) -> (pos, volume)
    tds = []                       # (season, defteam, pid)
    def_games = defaultdict(set)   # (season, defteam) -> game ids
    meta = {}

    for season in seasons:
        src = fetch(PBP.format(season=season), CACHE / f"pbp_{season}.csv.gz")
        print(f"  {season}: reading {src.name}", file=sys.stderr)
        with gzip.open(src, "rt", newline="", encoding="utf-8",
                       errors="replace") as fh:
            for play in csv.DictReader(fh):
                yl = _f(play.get("yardline_100"))
                off, dfn = play.get("posteam"), play.get("defteam")
                gid, sn = play.get("game_id"), str(play.get("season") or season)
                if not (gid and off and dfn) or yl is None:
                    continue
                if gid not in meta:
                    meta[gid] = (str(play.get("game_date") or "")[:10], sn,
                                 play.get("week"), play.get("home_team"),
                                 play.get("away_team"))
                def_games[(sn, dfn)].add(gid)

                rush = _f(play.get("rush_attempt"), 0) == 1
                pas = _f(play.get("pass_attempt"), 0) == 1
                if not (rush or pas):
                    continue
                pid = ((play.get("rusher_player_id") if rush
                        else play.get("receiver_player_id")) or "").strip()

                in_rz = yl <= RED_ZONE
                in_gl = yl <= GOAL_LINE or _f(play.get("goal_to_go"), 0) == 1
                if in_rz:
                    team_rz[(gid, off)] += 1
                else:
                    team_of[(gid, off)] += 1

                if (_f(play.get("touchdown"), 0) == 1
                        and (play.get("td_player_id") or "").strip()):
                    tds.append((sn, dfn, play["td_player_id"].strip()))

                if not pid:
                    continue
                # season volume, for working out who is WR1 on this team
                pos = positions.get(pid, "")
                k = (sn, off, pid)
                prev = season_use.get(k, (pos, 0))
                season_use[k] = (pos, prev[1] + 1)

                key = (gid, pid)
                r = rows.get(key)
                if r is None:
                    r = rows[key] = dict.fromkeys(
                        ["rz_targets", "rz_carries", "rz_tds", "gl_targets",
                         "gl_carries", "gl_tds", "of_touches"], 0)
                    r["team"], r["opp"], r["season"] = off, dfn, sn
                if not in_rz:
                    r["of_touches"] += 1
                else:
                    if rush:
                        r["rz_carries"] += 1
                        if in_gl:
                            r["gl_carries"] += 1
                    else:
                        r["rz_targets"] += 1
                        if in_gl:
                            r["gl_targets"] += 1
                    if (_f(play.get("touchdown"), 0) == 1
                            and (play.get("td_player_id") or "").strip() == pid):
                        r["rz_tds"] += 1
                        if in_gl:
                            r["gl_tds"] += 1

    slots = depth_slots(season_use)

    out = []
    for (gid, pid), r in rows.items():
        date, sn, week, home, away = meta.get(gid, ("", "", "", "", ""))
        tm_rz = team_rz.get((gid, r["team"]), 0)
        tm_of = team_of.get((gid, r["team"]), 0)
        touches = r["rz_targets"] + r["rz_carries"]
        out.append({
            "date": date, "game_id": gid, "season": sn, "week": week,
            "player_id": pid, "player": names.get(pid, pid),
            "position": positions.get(pid, ""),
            "slot": slots.get((r["season"], r["team"], pid), ""),
            "team": r["team"], "opp": r["opp"],
            "home": 1 if r["team"] == home else 0,
            "rz_targets": r["rz_targets"], "rz_carries": r["rz_carries"],
            "rz_touches": touches, "rz_tds": r["rz_tds"],
            "gl_targets": r["gl_targets"], "gl_carries": r["gl_carries"],
            "gl_touches": r["gl_targets"] + r["gl_carries"],
            "gl_tds": r["gl_tds"], "of_touches": r["of_touches"],
            "tm_rz_plays": tm_rz, "tm_of_plays": tm_of,
            "rz_share": round(touches / tm_rz, 3) if tm_rz else "",
            "of_share": round(r["of_touches"] / tm_of, 3) if tm_of else "",
        })
    out.sort(key=lambda r: (r["date"], r["game_id"], -r["rz_touches"]))

    # --- what each defence gives up, by the role that scored on it
    allowed = defaultdict(int)
    for sn, dfn, pid in tds:
        # a scorer's slot is defined on his own team, so find it
        slot = next((slots[(s2, t2, p2)] for (s2, t2, p2) in [k for k in
                     slots if k[2] == pid and k[0] == sn]), None)
        if slot:
            allowed[(sn, dfn, slot)] += 1
    defrows = []
    by_slot = defaultdict(list)
    for (sn, dfn, slot), n in allowed.items():
        g = len(def_games.get((sn, dfn), ())) or 1
        by_slot[(sn, slot)].append((n / g, dfn, n, g))
    for (sn, slot), items in by_slot.items():
        items.sort(key=lambda x: (-x[0], x[1]))
        for i, (per, dfn, n, g) in enumerate(items, start=1):
            defrows.append({"season": sn, "defense": dfn, "slot": slot,
                            "tds_allowed": n, "games": g,
                            "per_game": round(per, 3), "rank": i,
                            "of_teams": len(items)})
    defrows.sort(key=lambda r: (r["season"], r["slot"], r["rank"]))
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


def save(rows, defrows=None):
    LOGS.mkdir(parents=True, exist_ok=True)
    path = _write(LOGS / "NFL_rz.csv.gz", OUT_COLS, rows)
    if defrows:
        _write(LOGS / "NFL_def.csv.gz", DEF_COLS, defrows)
    return path


def load():
    path = LOGS / "NFL_rz.csv.gz"
    if not path.exists():
        return []
    with gzip.open(path, "rt", newline="", encoding="utf-8") as fh:
        return [dict(r) for r in csv.DictReader(fh)]


# ---------------------------------------------------------- reading it back

def _norm(n):
    import re
    n = str(n).lower().replace(".", "").replace("'", "").replace("-", " ")
    n = re.sub(r"\s+(jr|sr|ii|iii|iv|v)$", "", n.strip())
    return re.sub(r"\s+", " ", n)


_INDEX = None


def index():
    """Normalised name -> that player's games, oldest first. The two feeds
    agree on 99% of names once punctuation and suffixes come off, and they
    use identical team codes, so the name alone is a safe key."""
    global _INDEX
    if _INDEX is None:
        idx = {}
        for r in load():
            idx.setdefault(_norm(r.get("player", "")), []).append(r)
        for v in idx.values():
            v.sort(key=lambda r: r.get("date", ""))
        _INDEX = idx
    return _INDEX


_DEF = None


def defense():
    """(season, defense, slot) -> how it ranks against that role."""
    global _DEF
    if _DEF is None:
        path = LOGS / "NFL_def.csv.gz"
        out = {}
        if path.exists():
            with gzip.open(path, "rt", newline="", encoding="utf-8") as fh:
                for r in csv.DictReader(fh):
                    out[(r["season"], r["defense"], r["slot"])] = r
        _DEF = out
    return _DEF


def matchup(opp, slot, season=None):
    """Where this defence ranks against the role the player plays.

    Rank 1 is the softest: the defence giving up the most touchdowns a game
    to that slot. This is step one of the research path, turned into one
    number so the board can flag it without anyone going looking."""
    if not (opp and slot):
        return None
    d = defense()
    if season is None:
        seasons = sorted({k[0] for k in d}, reverse=True)
        season = seasons[0] if seasons else None
    r = d.get((str(season), opp, slot))
    if not r:
        return None
    return {"slot": slot, "opp": opp, "rank": int(r["rank"]),
            "of_teams": int(r["of_teams"]),
            "per_game": float(r["per_game"]),
            "tds": int(r["tds_allowed"]),
            "soft": int(r["rank"]) <= max(5, int(r["of_teams"]) // 4)}


def usage(player, last=6, opp=None):
    """Red zone workload over recent games. None if we have nothing."""
    games = index().get(_norm(player))
    if not games:
        return None
    tail = games[-last:]

    def num(r, k):
        try:
            return float(r.get(k) or 0)
        except ValueError:
            return 0.0

    n = len(tail)
    out = {
        "games": n,
        "season_games": len(games),
        "rz_touches": round(sum(num(r, "rz_touches") for r in tail) / n, 1),
        "gl_touches": round(sum(num(r, "gl_touches") for r in tail) / n, 1),
        "rz_tds": int(sum(num(r, "rz_tds") for r in tail)),
        "scored_in": sum(1 for r in tail if num(r, "rz_tds") > 0),
    }
    shares = [num(r, "rz_share") for r in tail if r.get("rz_share") not in ("", None)]
    out["rz_share"] = round(sum(shares) / len(shares), 3) if shares else None
    # The same player's share of the work outside the twenty. When these two
    # diverge you are looking at a committee: the back who carries between
    # the twenties is often not the one who gets it on the goal line.
    of = [num(r, "of_share") for r in tail if r.get("of_share") not in ("", None)]
    out["of_share"] = round(sum(of) / len(of), 3) if of else None
    out["slot"] = next((r.get("slot") for r in reversed(tail) if r.get("slot")), "")
    out["position"] = next((r.get("position") for r in reversed(tail)
                            if r.get("position")), "")
    out["team"] = tail[-1].get("team", "")
    if opp and out["slot"]:
        season = tail[-1].get("season")
        out["matchup"] = matchup(opp, out["slot"], season)
    if opp:
        vs = [r for r in games if r.get("opp") == opp]
        if vs:
            out["vs_opp_games"] = len(vs)
            out["vs_opp_touches"] = round(
                sum(num(r, "rz_touches") for r in vs) / len(vs), 1)
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("--seasons", default="2025,2026")
    s = sub.add_parser("show")
    s.add_argument("--player", required=True)
    s.add_argument("--last", type=int, default=8)
    a = ap.parse_args()

    if a.cmd == "build":
        seasons = [x.strip() for x in a.seasons.split(",") if x.strip()]
        rows, defrows = build(seasons)
        path = save(rows, defrows)
        games = len({r["game_id"] for r in rows})
        slotted = sum(1 for r in rows if r["slot"])
        print(f"{len(rows)} player-games across {games} games "
              f"({slotted} in a depth slot) -> {path}")
        print(f"{len(defrows)} defence-slot rows -> {LOGS / 'NFL_def.csv.gz'}")
    else:
        want = a.player.lower()
        mine = [r for r in load() if want in r["player"].lower()]
        mine.sort(key=lambda r: r["date"])
        if not mine:
            print("nobody by that name on file")
            return 1
        print(f'{mine[-1]["player"]} -- last {a.last} games\n')
        print(f'{"date":12s} {"opp":4s} {"rzT":>4s} {"rzC":>4s} '
              f'{"glT":>4s} {"glC":>4s} {"TD":>3s} {"share":>6s}')
        for r in mine[-a.last:]:
            print(f'{r["date"]:12s} {r["opp"]:4s} {r["rz_targets"]:>4s} '
                  f'{r["rz_carries"]:>4s} {r["gl_targets"]:>4s} '
                  f'{r["gl_carries"]:>4s} {r["rz_tds"]:>3s} {r["rz_share"]:>6s}')
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
