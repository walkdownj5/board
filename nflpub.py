"""
nflpub.py -- the free NFL inputs the board was missing, from nflverse.

Three feeds, all public, all on GitHub releases, none of them costing
anything:

  snap_counts    offensive snaps and snap share, per player per game
  advstats (def) what each DEFENDER individually allowed in coverage
  injuries       the weekly report, including the week not yet played

Why these three. The board's projection averages a player's past
RECEPTIONS, which is an outcome. Volume is the input, and it moves first:
a receiver whose snap share goes 49% -> 87% is about to catch more passes
before his average says so, and a tight end whose share collapses is about
to catch fewer. Averaging outcomes sees that two games late.

The coverage file is the part worth having. project.py can only ask what a
defence concedes to a POSITION GROUP, which is a team-level average. This
asks what one defender gave up: how often he was targeted, what he allowed
per target, at what depth. That is the matchup, rather than a proxy for it.

What is NOT here, so nobody goes looking: nflverse publishes no coverage
SHELL labels (Cover 0/1/2/3/4/6) and no alignment, and pbp_participation
stopped after 2023, so route participation and personnel groupings are gone
too. Those remain paid, from PFF or SIS. Per-defender coverage results are
the useful part and they are free.

    nflpub.py build --seasons 2025,2026    write the three logs
    nflpub.py show <player>                what is on file for him

Dates: nflverse gives week numbers, not dates, but pfr_game_id embeds the
date (202612200min -> 2026-12-20). Everything here carries a real date so a
date cutoff can be applied, which is the only way any of it can be
backtested honestly.
"""

import csv
import gzip
import io
import os
import sys
import urllib.request
from pathlib import Path

BASE = "https://github.com/nflverse/nflverse-data/releases/download/"
SNAPS = BASE + "snap_counts/snap_counts_{season}.csv.gz"
ADVDEF = BASE + "pfr_advstats/advstats_week_def_{season}.csv.gz"
ADVREC = BASE + "pfr_advstats/advstats_week_rec_{season}.csv.gz"
INJURY = BASE + "injuries/injuries_{season}.csv.gz"

HERE = Path(__file__).parent
LOGS = HERE / "data" / "logs"
CACHE = Path(os.environ.get("NFLPUB_CACHE", "/tmp/nflpub"))

SNAP_COLS = ["date", "season", "week", "player", "player_id", "position",
             "team", "opp", "off_snaps", "off_pct", "st_pct"]

COVER_COLS = ["date", "season", "week", "player", "player_id", "team", "opp",
              "targets", "cmp_allowed", "yards_allowed", "yds_per_tgt",
              "rating_allowed", "adot", "yac_allowed", "td_allowed",
              "pressures", "blitzed", "missed_tackle_pct"]

INJ_COLS = ["season", "week", "team", "player", "player_id", "position",
            "report_status", "practice_status", "injury"]


def fetch(url, dest):
    """Same lane nflrz.py uses: GitHub releases, which this box can reach."""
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


def read_gz(path):
    with gzip.open(path, "rt", encoding="utf-8", errors="replace") as fh:
        return list(csv.DictReader(fh))


def game_date(pfr_game_id):
    """202612200min -> 2026-12-20. nflverse gives no date on these files."""
    s = str(pfr_game_id or "")
    if len(s) < 8 or not s[:8].isdigit():
        return ""
    return f"{s[0:4]}-{s[4:6]}-{s[6:8]}"


def _norm(n):
    import re
    n = str(n).lower().replace(".", "").replace("'", "").replace("-", " ")
    n = re.sub(r"\s+(jr|sr|ii|iii|iv|v)$", "", n.strip())
    return re.sub(r"\s+", " ", n)


def board_ids():
    """Map normalised name -> the board's own player_id.

    The odds feed and nflverse share no identifier, so the join is by name.
    Imperfect, and deliberately left blank rather than guessed when a name
    does not match: a wrong id is worse than no id."""
    sys.path.insert(0, str(HERE))
    try:
        import stats
    except Exception:
        return {}
    out = {}
    for r in stats.load_rows("NFL"):
        p, pid = r.get("player"), r.get("player_id")
        if p and pid:
            out[_norm(p)] = pid
    return out


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def build(seasons):
    ids = board_ids()
    snaps, cover, inj = [], [], []

    for season in seasons:
        src = fetch(SNAPS.format(season=season), CACHE / f"snaps_{season}.csv.gz")
        for r in read_gz(src):
            snaps.append({
                "date": game_date(r.get("pfr_game_id")),
                "season": r.get("season"), "week": r.get("week"),
                "player": r.get("player"),
                "player_id": ids.get(_norm(r.get("player", "")), ""),
                "position": r.get("position"),
                "team": r.get("team"), "opp": r.get("opponent"),
                "off_snaps": r.get("offense_snaps"),
                "off_pct": r.get("offense_pct"),
                "st_pct": r.get("st_pct"),
            })

        src = fetch(ADVDEF.format(season=season), CACHE / f"advdef_{season}.csv.gz")
        for r in read_gz(src):
            cover.append({
                "date": game_date(r.get("pfr_game_id")),
                "season": r.get("season"), "week": r.get("week"),
                "player": r.get("pfr_player_name"),
                "player_id": ids.get(_norm(r.get("pfr_player_name", "")), ""),
                "team": r.get("team"), "opp": r.get("opponent"),
                "targets": r.get("def_targets"),
                "cmp_allowed": r.get("def_completions_allowed"),
                "yards_allowed": r.get("def_yards_allowed"),
                "yds_per_tgt": r.get("def_yards_allowed_per_tgt"),
                "rating_allowed": r.get("def_passer_rating_allowed"),
                "adot": r.get("def_adot"),
                "yac_allowed": r.get("def_yards_after_catch"),
                "td_allowed": r.get("def_receiving_td_allowed"),
                "pressures": r.get("def_pressures"),
                "blitzed": r.get("def_times_blitzed"),
                "missed_tackle_pct": r.get("def_missed_tackle_pct"),
            })

        try:
            src = fetch(INJURY.format(season=season), CACHE / f"inj_{season}.csv.gz")
        except Exception as e:
            print(f"  injuries {season}: {e}")
            src = None
        for r in (read_gz(src) if src else []):
            name = r.get("full_name") or " ".join(
                x for x in (r.get("first_name"), r.get("last_name")) if x)
            inj.append({
                "season": r.get("season"), "week": r.get("week"),
                "team": r.get("team"), "player": name,
                "player_id": ids.get(_norm(name), ""),
                "position": r.get("position"),
                "report_status": r.get("report_status"),
                "practice_status": r.get("practice_status"),
                "injury": r.get("report_primary_injury")
                          or r.get("practice_primary_injury") or "",
            })

    LOGS.mkdir(parents=True, exist_ok=True)
    for path, cols, rows in (
            (LOGS / "NFL_snaps.csv.gz", SNAP_COLS, snaps),
            (LOGS / "NFL_cover.csv.gz", COVER_COLS, cover),
            (LOGS / "NFL_inj.csv.gz", INJ_COLS, inj)):
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)
        with gzip.open(path, "wt", newline="", encoding="utf-8") as fh:
            fh.write(buf.getvalue())
        matched = sum(1 for r in rows if r.get("player_id"))
        print(f"  {path.name:<18} {len(rows):>6} rows  "
              f"({matched} joined to a board player_id)")
    return snaps, cover, inj


def load(name, cols):
    path = LOGS / name
    if not path.exists():
        return []
    return read_gz(path)


def snap_trend(player_id=None, player=None, last=6, before=None):
    """Snap share over his recent games, newest last.

    before: only games strictly before that day, so this can be asked as of
    the moment a bet went in rather than as of now."""
    rows = load("NFL_snaps.csv.gz", SNAP_COLS)
    want = _norm(player) if player else None
    out = [r for r in rows
           if (player_id and r.get("player_id") == player_id)
           or (want and _norm(r.get("player", "")) == want)]
    if before:
        cut = str(before)[:10]
        out = [r for r in out if (r.get("date") or "") < cut]
    out.sort(key=lambda r: (r.get("date") or "", int(r.get("week") or 0)))
    return out[-last:]


def main(argv):
    if len(argv) > 1 and argv[1] == "build":
        seasons = [2026]
        for i, a in enumerate(argv):
            if a == "--seasons" and i + 1 < len(argv):
                seasons = [int(x) for x in argv[i + 1].split(",")]
        build(seasons)
        return 0
    if len(argv) > 2 and argv[1] == "show":
        who = " ".join(argv[2:])
        rows = snap_trend(player=who, last=8)
        if not rows:
            print(f"nothing on file for {who}")
            return 1
        print(f"{who} -- offensive snap share")
        for r in rows:
            pct = _f(r.get("off_pct"))
            print(f"  {r.get('date','?'):<12} wk {r.get('week','?'):>2} "
                  f"vs {r.get('opp',''):<4} {r.get('off_snaps',''):>4} snaps"
                  f"  {('%.0f%%' % (pct * 100)) if pct is not None else '-':>6}")
        return 0
    print(__doc__)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
