#!/usr/bin/env python3
"""
stats.py -- game logs and matchup context for the board.

SportsGameOdds is an odds API, not a stats API: there is no L10 endpoint, no
defensive rankings, no minutes splits. But every finalized event carries a
`results.game` object holding a full box score -- every player, both teams.
Walk the finalized events once, keep the box scores, and every research tab
the props need is a groupby away.

    stats.py backfill --league NBA --days 400   one-off, builds the history
    stats.py live     --leagues NBA,NHL         games that ended tonight
    stats.py update   --leagues NBA,NFL         yesterday's corrected numbers
    stats.py context  --league NBA --player JAYSON_TATUM_1_NBA \
                      --stat assists --line 6.5 --opp DETROIT_PISTONS_NBA
    stats.py probe    --league NHL              show a league's stat keys

Logs live in data/logs/<LEAGUE>.csv.gz        one row per player-game
           data/logs/<LEAGUE>_team.csv.gz     one row per team-game

Coverage on this API starts around February 2024 and is deepest on the big
leagues, so a 400-day backfill is about as far as NBA/NFL history goes.
"""

import argparse
import csv
import gzip
import io
import json
import os
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE = "https://api.sportsgameodds.com/v2/events"
PLAYERS_URL = "https://api.sportsgameodds.com/v2/players"
KEY_FILE = Path.home() / ".sgo_key"
LOGS = Path(__file__).parent / "data" / "logs"

# Trimming the odds out of the response is purely a speed and bandwidth move.
# Billing is per event, so this costs nothing either way -- but a finalized
# NFL event with its full odds book attached is ~2MB, and we want none of it.
TRIM_ODDS = "points-all-game-ou-over"

# Keys on a player or team object that are labels, not measurements.
NOT_A_STAT = {"playerID", "teamID", "name", "firstName", "lastName", "alias",
              "position", "started", "statEntityID"}

# The statID in an oddID ("assists-JAYSON_TATUM_1_NBA-game-ou-over") is spelled
# exactly like the box-score key -- combos included, which the API reports
# ready-made as "points+rebounds+assists". So this map is only for the
# exceptions: a value here of None means "we cannot verify it, show nothing".
STAT_ALIASES = {
    "fantasyScore": None,    # every book scores it differently
}


# --------------------------------------------------------------- the network

def read_key(cli=None):
    if cli:
        return cli.strip()
    if os.environ.get("SGO_KEY"):
        return os.environ["SGO_KEY"].strip()
    if KEY_FILE.exists():
        return KEY_FILE.read_text().strip()
    sys.exit(f"No API key in {KEY_FILE}")


def api(key, **params):
    params["apiKey"] = key
    url = f"{BASE}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={
        "Accept": "application/json", "User-Agent": "stats/1.0"})
    waits = [15, 30, 60, 120, 180]
    for attempt in range(len(waits) + 1):
        try:
            with urllib.request.urlopen(req, timeout=90) as r:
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


def is_done(ev):
    """Has this game ended? `completed` flips the moment it does; `finalized`
    can lag it by most of a day while stat corrections land, so waiting on
    finalized costs us same-day form."""
    st = ev.get("status") or {}
    return bool(st.get("completed") or st.get("ended")
                or str(st.get("displayShort", "")).upper() in ("F", "FT", "FINAL"))


def fetch_positions(key, league, pause=0.5, max_pages=120):
    """Player positions from the odds feed itself.

    The box scores say what a player did and never what he is, and the whole
    NBA research path turns on what a defence concedes to guards as against
    bigs. This endpoint keys on the same playerIDs the box scores use, so
    there is no name matching to get wrong."""
    out, cursor, pages = [], None, 0
    while pages < max_pages:
        params = {"leagueID": league, "limit": 100, "apiKey": key}
        if cursor:
            params["cursor"] = cursor
        url = f"{PLAYERS_URL}?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(url, headers={
            "Accept": "application/json", "User-Agent": "stats/1.0"})
        with urllib.request.urlopen(req, timeout=60) as r:
            payload = json.load(r)
        batch = payload.get("data") or []
        for p in batch:
            pid = p.get("playerID")
            if not pid:
                continue
            out.append({"player_id": pid,
                        "player": (p.get("names") or {}).get("display") or "",
                        "position": (p.get("position") or "").strip().upper(),
                        "team": p.get("teamID") or ""})
        cursor = payload.get("nextCursor") or ""
        pages += 1
        if not cursor or not batch:
            break
        time.sleep(pause)
    return out


def positions_path(league):
    LOGS.mkdir(parents=True, exist_ok=True)
    return LOGS / f"{league.upper()}_players.csv.gz"


def save_positions(league, rows):
    path = positions_path(league)
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=["player_id", "player", "position", "team"],
                       extrasaction="ignore")
    w.writeheader()
    for r in rows:
        w.writerow(r)
    with gzip.open(path, "wt", newline="", encoding="utf-8") as fh:
        fh.write(buf.getvalue())
    _CACHE.clear()
    return path


# The feed spells the same job several ways: G, SG, GF, G-F. For a matchup
# all that matters is guard, forward or big, and a hybrid is read by what
# is listed first, which is how the feed orders a primary role.
_POS_BUCKET = {"PG": "G", "SG": "G", "G": "G", "GF": "G", "G-F": "G",
               "SF": "F", "PF": "F", "F": "F", "FG": "F", "F-G": "F",
               "FC": "F", "F-C": "F",
               "C": "C", "CF": "C", "C-F": "C"}


# Hockey and basketball both use C and G and mean different things by them:
# a G in the NBA is a guard, in the NHL a goalie. So bucketing has to know
# which sport it is looking at.
_NHL_BUCKET = {"C": "F", "L": "F", "R": "F", "LW": "F", "RW": "F", "W": "F",
               "F": "F", "D": "D", "G": "G"}

# Football positions already say what they are; grouping them would throw
# away the thing that matters, which is that a WR is not a TE.
_NFL_KEEP = {"QB", "RB", "FB", "WR", "TE", "K", "PK"}


def bucket(pos, league=None):
    """The position group a matchup is read against, for this sport."""
    p = str(pos or "").strip().upper().replace("/", "-")
    if not p:
        return ""
    lg = str(league or "").upper()
    if lg in ("NHL", "AHL", "SHL", "KHL"):
        return _NHL_BUCKET.get(p, _NHL_BUCKET.get(p[:1], ""))
    if lg in ("NFL", "NCAAF"):
        return p if p in _NFL_KEEP else ""
    if p in _POS_BUCKET:
        return _POS_BUCKET[p]
    return _POS_BUCKET.get(p[:1], "")


def positions(league):
    """player_id -> position."""
    ck = (str(LOGS), league.upper(), "pos")
    if ck in _CACHE:
        return _CACHE[ck]
    path = positions_path(league)
    out = {}
    if path.exists():
        with gzip.open(path, "rt", newline="", encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                if r.get("player_id") and r.get("position"):
                    out[r["player_id"]] = r["position"]
    _CACHE[ck] = out
    return out


def position_defense(league, stat, since=None, before=None, min_games=3,
                     group=True):
    ck = (str(LOGS), league.upper(), "posdef", stat, since, before,
          min_games, group)
    if ck in _CACHE:
        return _CACHE[ck]
    out = _position_defense(league, stat, since, before, min_games, group)
    _CACHE[ck] = out
    return out


def _position_defense(league, stat, since=None, before=None, min_games=3,
                      group=True):
    """What each defence concedes to each position, per game, with a rank.

    Step one of the research path: find the position group a defence cannot
    handle, then see whether your player's own average sits inside it."""
    pos = positions(league)
    if not pos:
        return {}
    rows = load_rows(league)
    if since:
        rows = [r for r in rows if r.get("date", "") >= since]
    if before:
        # Everything this defence had conceded BEFORE the given day. Without
        # this the table is built from games that had not been played when
        # the bet went in, and a backtest reads its own answer.
        cut = str(before)[:10]
        rows = [r for r in rows if r.get("date", "")[:10] < cut]
    tot = defaultdict(float)
    games = defaultdict(set)
    for r in rows:
        p = pos.get(r.get("player_id", ""))
        if group:
            p = bucket(p, league)
        opp = r.get("opp_short") or r.get("opp")
        if not (p and opp):
            continue
        v = r.get(stat)
        if v in (None, ""):
            continue
        try:
            tot[(opp, p)] += float(v)
        except ValueError:
            continue
        games[(opp, p)].add(r.get("event_id"))
    per = {k: tot[k] / len(games[k]) for k in tot
           if len(games[k]) >= min_games}
    out = {}
    by_pos = defaultdict(list)
    for (opp, p), v in per.items():
        by_pos[p].append((v, opp))
    for p, items in by_pos.items():
        items.sort(key=lambda x: (-x[0], x[1]))
        for i, (v, opp) in enumerate(items, start=1):
            out[(opp, p)] = {"rank": i, "of_teams": len(items),
                             "per_game": round(v, 2), "position": p}
    return out


def iter_events(key, league, after, before, trim=True, page=100, cap=None,
                pause=0.4, require_final=True):
    """Page match events in a window, oldest first.

    require_final=True asks the API for finalized events only -- right for a
    backfill, where corrected numbers matter more than speed. False asks for
    everything that has started and keeps the ones that have ended, which is
    how a game that finished an hour ago reaches the board tonight."""
    cursor, seen = None, 0
    while True:
        params = dict(leagueID=league, type="match",
                      startsAfter=after, startsBefore=before, limit=page)
        if require_final:
            params["finalized"] = "true"
        if trim:
            params["oddIDs"] = TRIM_ODDS
            params["includeAltLines"] = "false"
        if cursor:
            params["cursor"] = cursor
        payload = api(key, **params)
        batch = payload.get("data") or []
        for ev in batch:
            if not require_final and not is_done(ev):
                continue          # still in progress; its box score is partial
            yield ev
            seen += 1
            if cap and seen >= cap:
                return
        cursor = payload.get("nextCursor") or ""
        if not cursor or not batch:
            return
        time.sleep(pause)


# --------------------------------------------------------------- extraction

def _num(v):
    if isinstance(v, bool):
        return 1.0 if v else 0.0
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f


def extract(ev):
    """One event -> (player rows, team rows). Empty if it has no box score."""
    results = (ev.get("results") or {}).get("game") or {}
    if not results:
        return [], []
    players = ev.get("players") or {}
    teams = ev.get("teams") or {}
    league = ev.get("leagueID") or ""
    eid = ev.get("eventID") or ""
    start = ((ev.get("status") or {}).get("startsAt") or "")[:10]
    if not (eid and start):
        return [], []

    side_team, side_short = {}, {}
    for side in ("home", "away"):
        t = teams.get(side) or {}
        names = t.get("names") or {}
        side_team[side] = t.get("teamID") or names.get("short") or side
        side_short[side] = names.get("short") or side_team[side]
    home_id, away_id = side_team["home"], side_team["away"]
    short_of = {home_id: side_short["home"], away_id: side_short["away"]}

    team_rows = []
    for side in ("home", "away"):
        blob = results.get(side)
        if not isinstance(blob, dict):
            continue
        row = {"date": start, "event_id": eid, "league": league,
               "team": side_team[side],
               "opp": away_id if side == "home" else home_id,
               "team_short": side_short[side],
               "opp_short": side_short["away" if side == "home" else "home"],
               "home": 1 if side == "home" else 0}
        for k, v in blob.items():
            if k in NOT_A_STAT:
                continue
            n = _num(v)
            if n is not None:
                row[k] = n
        team_rows.append(row)

    player_rows = []
    for pid, blob in results.items():
        if pid in ("home", "away", "side1", "side2") or not isinstance(blob, dict):
            continue
        meta = players.get(pid) or {}
        team = meta.get("teamID") or ""
        if team == home_id:
            is_home, opp = 1, away_id
        elif team == away_id:
            is_home, opp = 0, home_id
        else:
            # No team on the player record -- can't place them in the matchup.
            continue
        row = {"date": start, "event_id": eid, "league": league,
               "player_id": pid,
               "player": meta.get("name") or pid.replace("_", " ").title(),
               "team": team, "opp": opp,
               "team_short": short_of.get(team, team),
               "opp_short": short_of.get(opp, opp),
               "home": is_home}
        got = False
        for k, v in blob.items():
            if k in NOT_A_STAT:
                continue
            n = _num(v)
            if n is not None:
                row[k] = n
                got = True
        if got:
            player_rows.append(row)

    return player_rows, team_rows


# ------------------------------------------------------------------ storage

def _path(league, team=False):
    LOGS.mkdir(parents=True, exist_ok=True)
    tag = "_team" if team else ""
    return LOGS / f"{league.upper()}{tag}.csv.gz"


_CACHE = {}


def load_rows(league, team=False):
    ck = (str(LOGS), league.upper(), team)
    if ck in _CACHE:
        return _CACHE[ck]
    p = _path(league, team)
    if not p.exists():
        _CACHE[ck] = []
        return []
    with gzip.open(p, "rt", newline="", encoding="utf-8") as fh:
        _CACHE[ck] = [dict(r) for r in csv.DictReader(fh)]
    return _CACHE[ck]


def team_of(league):
    """player_id -> the short team name on their most recent game."""
    ck = (str(LOGS), league.upper(), "teamidx")
    if ck in _CACHE:
        return _CACHE[ck]
    idx = {}
    for r in sorted(load_rows(league), key=lambda r: r.get("date", "")):
        if r.get("player_id"):
            idx[r["player_id"]] = r.get("team_short") or r.get("team") or ""
    _CACHE[ck] = idx
    return idx


def save_rows(league, rows, team=False):
    if not rows:
        return 0
    _CACHE.clear()
    lead = (["date", "event_id", "league", "team", "opp",
             "team_short", "opp_short", "home"] if team else
            ["date", "event_id", "league", "player_id", "player", "team", "opp",
             "team_short", "opp_short", "home"])
    extra = sorted({k for r in rows for k in r} - set(lead))
    cols = lead + extra
    rows = sorted(rows, key=lambda r: (r.get("date", ""), r.get("event_id", ""),
                                       r.get("player_id", r.get("team", ""))))
    p = _path(league, team)
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    for r in rows:
        w.writerow(r)
    with gzip.open(p, "wt", newline="", encoding="utf-8") as fh:
        fh.write(buf.getvalue())
    return len(rows)


def merge(old, new, keys):
    """New rows win on a key collision -- a re-pulled game is a corrected one."""
    index = {tuple(str(r.get(k, "")) for k in keys): r for r in old}
    for r in new:
        index[tuple(str(r.get(k, "")) for k in keys)] = r
    return list(index.values())


def covered(league):
    """Dates we already have finals for."""
    return {r.get("date") for r in load_rows(league) if r.get("date")}


def pull(key, league, after, before, quiet=False, pause=0.4, require_final=True):
    pr, tr, n = [], [], 0
    for ev in iter_events(key, league, after, before, pause=pause,
                          require_final=require_final):
        p, t = extract(ev)
        pr.extend(p)
        tr.extend(t)
        n += 1
    if not quiet:
        print(f"  {league}: {n} events, {len(pr)} player-games", file=sys.stderr)
    if pr:
        save_rows(league, merge(load_rows(league), pr,
                                ["event_id", "player_id"]))
    if tr:
        save_rows(league, merge(load_rows(league, True), tr,
                                ["event_id", "team"]), team=True)
    return n


# ------------------------------------------------------------------ context

def _vals(rows, stat):
    out = []
    for r in rows:
        v = r.get(stat)
        if v not in (None, ""):
            try:
                out.append(float(v))
            except ValueError:
                pass
    return out


def _mean(xs):
    return round(statistics.fmean(xs), 2) if xs else None


def _hit(xs, line, side="over"):
    """(games cleared, games measured). A push counts against the bet."""
    if not xs or line is None:
        return None
    n = sum(1 for x in xs if (x > line if side == "over" else x < line))
    return (n, len(xs))


def resolve_stat(market):
    """Market token from an oddID -> box-score key(s)."""
    if market in STAT_ALIASES:
        return STAT_ALIASES[market]
    return market


def _team_alias(league):
    """short name -> teamID, so either spelling resolves."""
    out = {}
    for r in load_rows(league, team=True):
        if r.get("team_short") and r.get("team"):
            out[r["team_short"]] = r["team"]
    return out


def defensive_ranks(league, stat, since=None):
    """Each team's rank in `stat` allowed per game. Rank 1 allows the most."""
    team_rows = load_rows(league, team=True)
    if since:
        team_rows = [r for r in team_rows if r.get("date", "") >= since]
    by_event = defaultdict(dict)
    for r in team_rows:
        by_event[r.get("event_id")][r.get("team")] = r
    allowed = defaultdict(list)
    for sides in by_event.values():
        if len(sides) != 2:
            continue
        (ta, ra), (tb, rb) = list(sides.items())
        for me, theirs in ((ta, rb), (tb, ra)):
            v = theirs.get(stat)
            if v in (None, "") and "+" in stat:
                parts = [theirs.get(x.strip()) for x in stat.split("+")]
                if all(x not in (None, "") for x in parts):
                    try:
                        v = sum(float(x) for x in parts)
                    except ValueError:
                        v = None
            if v not in (None, ""):
                try:
                    allowed[me].append(float(v))
                except ValueError:
                    pass
    avg = {t: statistics.fmean(v) for t, v in allowed.items() if v}
    order = sorted(avg, key=lambda t: -avg[t])
    return {t: (i + 1, round(avg[t], 2), len(order)) for i, t in enumerate(order)}


def context(league, player_id, market, line=None, opp=None, home=None,
            season_start=None, side="over"):
    """Everything the board wants to show under one prop."""
    stat = resolve_stat(market)
    if stat is None:
        return None
    combo = stat if isinstance(stat, tuple) else (stat,)

    rows = [r for r in load_rows(league) if r.get("player_id") == player_id]
    if season_start:
        rows = [r for r in rows if r.get("date", "") >= season_start]
    rows.sort(key=lambda r: r.get("date", ""))
    if not rows:
        return None

    # A combo market reads straight off the box score when the feed carries
    # it, but it only does so sometimes -- so fall back to adding the parts.
    def one(r, key):
        v = r.get(key)
        if v not in (None, ""):
            try:
                return float(v)
            except ValueError:
                pass
        if "+" not in key:
            return None
        total = 0.0
        for part in key.split("+"):
            pv = r.get(part.strip())
            if pv in (None, ""):
                return None
            try:
                total += float(pv)
            except ValueError:
                return None
        return total

    def value_of(r):
        total = 0.0
        for s in combo:
            v = one(r, s)
            if v is None:
                return None
            total += v
        return total

    series = [(r, value_of(r)) for r in rows]
    series = [(r, v) for r, v in series if v is not None]
    if not series:
        return None
    played = [r for r, _ in series]
    xs = [v for _, v in series]

    out = {
        "player": played[-1].get("player"),
        "stat": " + ".join(combo),
        "games": len(xs),
        "line": line,
        "season_avg": _mean(xs),
        "season_hit": _hit(xs, line, side),
        "side": side,
        "opp_short": opp or "",
        "home": home,
        "last_game": xs[-1],
    }
    for n in (5, 10, 15, 20):
        tail = xs[-n:]
        out[f"l{n}"] = _mean(tail)
        out[f"l{n}_hit"] = _hit(tail, line, side)
        out[f"l{n}_games"] = len(tail)

    h = [v for r, v in series if str(r.get("home")) == "1"]
    a = [v for r, v in series if str(r.get("home")) == "0"]
    out["home_avg"], out["away_avg"] = _mean(h), _mean(a)
    out["split_avg"] = out["home_avg"] if home else out["away_avg"]

    def is_opp(r):
        return opp in (r.get("opp"), r.get("opp_short"))

    if opp:
        vs = [v for r, v in series if is_opp(r)]
        out["h2h_games"] = len(vs)
        out["h2h_avg"] = _mean(vs)
        out["h2h_hit"] = _hit(vs, line, side)

    # Workload. Basketball reports minutesPlayed; fall back to the seconds.
    mins, scale = _vals(played, "minutesPlayed"), 1.0
    if not mins:
        mins, scale = _vals(played, "secondsPlayed"), 1 / 60
    if mins:
        out["min_season"] = round(statistics.fmean(mins) * scale, 1)
        out["min_l5"] = round(statistics.fmean(mins[-5:]) * scale, 1)

    if opp:
        for s in combo:
            ranks = defensive_ranks(league, s, since=season_start)
            hit = ranks.get(opp) or ranks.get(_team_alias(league).get(opp))
            if hit:
                rank, per_game, total = hit
                out.setdefault("def_rank", []).append(
                    {"stat": s, "rank": rank, "of": total, "allowed": per_game})
    return out


# ---------------------------------------------------------------------- cli

def season_floor(days):
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("backfill", help="build history for a league")
    b.add_argument("--league", required=True)
    b.add_argument("--days", type=int, default=400)
    b.add_argument("--chunk", type=int, default=30, help="window size in days")
    b.add_argument("--pause", type=float, default=1.2,
                   help="seconds between pages; raise it if you get 429s")
    b.add_argument("--key")

    u = sub.add_parser("update", help="pull recent finals only")
    u.add_argument("--leagues", default="NBA,NFL,NHL,NCAAF,NCAAB")
    u.add_argument("--days", type=int, default=4)
    u.add_argument("--key")

    lv = sub.add_parser("live", help="tonight's finished games, same day")
    lv.add_argument("--leagues", default="NBA,NFL,NHL,NCAAF,NCAAB")
    lv.add_argument("--hours", type=int, default=36)
    lv.add_argument("--key")

    c = sub.add_parser("context", help="research context for one prop")
    c.add_argument("--league", required=True)
    c.add_argument("--player", required=True)
    c.add_argument("--stat", required=True)
    c.add_argument("--line", type=float)
    c.add_argument("--opp")
    c.add_argument("--home", action="store_true")
    c.add_argument("--season-start")
    c.add_argument("--side", default="over", choices=["over", "under"])

    pp = sub.add_parser("positions", help="cache player positions for a league")
    pp.add_argument("--leagues", default="NBA,NFL,NHL")
    pp.add_argument("--key")

    p = sub.add_parser("probe", help="show the stat keys a league reports")
    p.add_argument("--league", required=True)
    p.add_argument("--key")

    a = ap.parse_args()

    if a.cmd == "backfill":
        key = read_key(a.key)
        league = a.league.upper()
        now = datetime.now(timezone.utc)
        start = now - timedelta(days=a.days)
        # Anything older than this is settled; if we hold it, don't re-ask.
        settled = (now - timedelta(days=3)).strftime("%Y-%m-%d")
        have = covered(league)
        total, skipped, stopped = 0, 0, None
        while start < now:
            stop = min(start + timedelta(days=a.chunk), now)
            lo, hi = start.strftime("%Y-%m-%d"), stop.strftime("%Y-%m-%d")
            window = {d for d in have if lo <= d < hi}
            if window and hi <= settled:
                skipped += 1
                start = stop
                continue
            try:
                total += pull(key, league, lo, hi, pause=a.pause)
            except RuntimeError as e:
                # Keep what we pulled. The next run picks up from here.
                stopped = f"{lo}..{hi}: {e}"
                break
            start = stop
        rows = load_rows(league)
        print(f"{league}: +{total} events this run, {skipped} windows already held, "
              f"{len(rows)} player-games on file")
        if stopped:
            print(f"stopped early at {stopped}", file=sys.stderr)
            print("work so far is saved -- run it again to resume", file=sys.stderr)

    elif a.cmd == "update":
        key = read_key(a.key)
        after = season_floor(a.days)
        before = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%d")
        for league in [x.strip().upper() for x in a.leagues.split(",") if x.strip()]:
            try:
                pull(key, league, after, before, pause=1.0)
            except RuntimeError as e:
                print(f"  {league}: {e}", file=sys.stderr)

    elif a.cmd == "live":
        key = read_key(a.key)
        now = datetime.now(timezone.utc)
        after = (now - timedelta(hours=a.hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
        before = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        for league in [x.strip().upper() for x in a.leagues.split(",") if x.strip()]:
            try:
                pull(key, league, after, before, pause=1.0, require_final=False)
            except RuntimeError as e:
                print(f"  {league}: {e}", file=sys.stderr)

    elif a.cmd == "positions":
        key = read_key(a.key)
        for league in [x.strip().upper() for x in a.leagues.split(",") if x.strip()]:
            try:
                rows = fetch_positions(key, league)
            except Exception as e:
                print(f"  {league}: {e}", file=sys.stderr)
                continue
            save_positions(league, rows)
            kinds = sorted({r["position"] for r in rows if r["position"]})
            print(f"  {league}: {len(rows)} players, positions {kinds}")

    elif a.cmd == "context":
        out = context(a.league.upper(), a.player, a.stat, a.line, a.opp,
                      a.home, a.season_start, a.side)
        print(json.dumps(out, indent=2) if out else "no history")

    elif a.cmd == "probe":
        key = read_key(a.key)
        after = season_floor(14)
        before = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%d")
        for ev in iter_events(key, a.league.upper(), after, before, cap=1):
            pr, tr = extract(ev)
            print(f"event   {ev.get('eventID')}  {ev.get('status',{}).get('startsAt','')[:10]}")
            if pr:
                print(f"player  {sorted(set(pr[0]) - {'date','event_id','league','player_id','player','team','opp','home'})}")
            if tr:
                print(f"team    {sorted(set(tr[0]) - {'date','event_id','league','team','opp','home'})}")
            if not pr:
                print("no player box score for this league")
            return
        print("no finalized events in the last 14 days")


if __name__ == "__main__":
    main()
