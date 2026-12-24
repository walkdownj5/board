#!/usr/bin/env python3
"""
render.py - turn edge.py results into a phone-friendly page.

    python3 render.py --leagues NFL,NHL,NBA --out ~/plays.html

Writes one self-contained HTML file. No server, no internet, no
dependencies -- open it in Chrome on the Chromebook or send it to
your phone.
"""

import argparse
import html
import json
import importlib.util
import re
import os
import sys
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).parent


def load_edge():
    spec = importlib.util.spec_from_file_location("edge", HERE / "edge.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def load_stats():
    """Optional. No game logs on disk just means no research block."""
    try:
        spec = importlib.util.spec_from_file_location("stats", HERE / "stats.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except Exception:
        return None


def load_nflrz():
    """Optional, NFL only. No file on disk just means no red zone line."""
    try:
        spec = importlib.util.spec_from_file_location("nflrz", HERE / "nflrz.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod if mod.load() else None
    except Exception:
        return None


def load_project():
    """Optional. The projection half of the board: what this player should
    do against THIS defence, which is a different question from whether a
    book has mispriced him. No logs on disk just means no projection line."""
    try:
        spec = importlib.util.spec_from_file_location("project", HERE / "project.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except Exception:
        return None


STATS = load_stats()
NFLRZ = load_nflrz()
PROJECT = load_project()
_CTX = {}

# Markets where red zone workload bears on the bet. A player's share of the
# snaps inside the twenty is most of an anytime-touchdown price, and the odds
# feed carries nothing like it.
RZ_MARKETS = ("touchdowns", "firstTouchdown", "lastTouchdown",
              "receiving_touchdowns", "rushing_touchdowns",
              "receiving_receptions", "receiving_yards", "receiving_targets",
              "rushing_attempts", "rushing_yards")


def _matchup_sides(m):
    """'BOS @ DET' -> ('BOS', 'DET'). Away first, as the API writes it."""
    bits = [x.strip() for x in str(m or "").split("@")]
    return (bits[0], bits[1]) if len(bits) == 2 else ("", "")


def context_for(top, mk, sd, ln):
    """Recent form and matchup for one prop, or None if we have no history."""
    if STATS is None:
        return None
    lg = (top.get("league") or "").upper()
    pid = top.get("player_id") or ""
    if not pid:
        bits = str(top.get("odd_id") or "").split("-")
        pid = bits[1] if len(bits) > 2 else ""
    if not (lg and pid):
        return None
    away, home_t = _matchup_sides(top.get("matchup"))
    mine = STATS.team_of(lg).get(pid, "")
    if mine and mine in (away, home_t):
        is_home = (mine == home_t)
        opp = away if is_home else home_t
    else:
        is_home, opp = None, None
    key = (lg, pid, mk, ln, sd, opp)
    if key not in _CTX:
        try:
            _CTX[key] = STATS.context(lg, pid, mk, ln, opp, is_home,
                                      side=("under" if sd == "under" else "over"))
        except Exception:
            _CTX[key] = None
    return _CTX[key]


STAT_WORDS = {
    "threePointersMade": "threes made",
    "shots_onGoal": "shots on goal",
    "receiving_receptions": "receptions",
    "defense_combinedTackles": "tackles",
    "fieldGoals_made": "field goals made",
}


def _statname(stat):
    """shots_onGoal -> shots on goal; points+rebounds+assists -> points + ..."""
    parts = []
    for chunk in str(stat).split("+"):
        chunk = chunk.strip()
        words = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", chunk.replace("_", " "))
        parts.append(STAT_WORDS.get(chunk, words.lower()))
    return " + ".join(parts)


POS_WORD = {"G": "guards", "F": "forwards", "C": "centres", "D": "defencemen",
            "WR": "receivers", "RB": "backs", "TE": "tight ends", "QB": "quarterbacks"}

# Leagues where the odds feed gives positions and the box scores give the
# stat, so a defence can be read by the position it struggles with.
SCRIPT_LEAGUES = ("NBA", "NHL")


def script_note(top, mk):
    """What this defence concedes to the position the player plays.

    The first move in the research path, for the leagues where it applies.
    The feed only separates guards, forwards and centres, not PG from SG,
    so this is the rank rather than a per-player number -- the group total
    is not something one player's average can be set against."""
    lg = (top.get("league") or "").upper()
    if STATS is None or lg not in SCRIPT_LEAGUES:
        return ""
    pid = top.get("player_id") or ""
    if not pid:
        return ""
    pos = STATS.bucket(STATS.positions(lg).get(pid, ""), lg)
    if not pos:
        return ""
    away, home_t = _matchup_sides(top.get("matchup"))
    mine = STATS.team_of(lg).get(pid, "")
    if mine not in (away, home_t):
        return ""
    opp = away if mine == home_t else home_t
    try:
        table = STATS.position_defense(lg, mk)
    except Exception:
        return ""
    cell = table.get((opp, pos))
    if not cell:
        return ""
    soft = cell["rank"] <= max(4, cell["of_teams"] // 4)
    word = POS_WORD.get(pos, pos)
    return (f'<div class="fn rz{" soft" if soft else ""}">'
            f'{html.escape(opp)} concedes the {_ordinal(cell["rank"])}-most '
            f'{html.escape(_statname(mk))} to {word} '
            f'({cell["per_game"]:.1f} a game to the group)'
            f'{" &mdash; soft spot" if soft else ""}</div>')


# Leagues where a projection can be built: the box scores carry the stat and
# the feed carries positions, so project_any has both halves it needs.
PROJECT_LEAGUES = ("NBA", "NFL")

# Inside this, a projection and a line are the same number once you allow for
# the noise in either. Shown, never called agreement.
PROJ_FLAT = 0.04


def projection_note(top, mk, sd, ln):
    """A second opinion, built from the player rather than from the market.

    The rest of the board asks whether one book is out of line with the
    sharpest price available. This asks whether the number itself is soft:
    the player's own recency-weighted baseline, scaled by what this defence
    concedes to his position. The two can disagree, and when they do that is
    worth seeing rather than hiding.

    Not a filter. Nothing is dropped for failing it, and nothing has yet
    shown that it should be -- the board's own paper record is the only
    thing that can earn it that, and it needs a forward sample first."""
    if PROJECT is None or STATS is None or ln is None:
        return ""
    lg = (top.get("league") or "").upper()
    if lg not in PROJECT_LEAGUES:
        return ""
    pid = top.get("player_id") or ""
    if not pid:
        return ""
    away, home_t = _matchup_sides(top.get("matchup"))
    mine = STATS.team_of(lg).get(pid, "")
    if mine not in (away, home_t):
        return ""
    opp = away if mine == home_t else home_t
    try:
        p = PROJECT.project_any(lg, pid, mk, opp)
    except Exception:
        return ""
    if not p:
        return ""

    proj = p["projection"]
    rel = (proj - ln) / ln if ln else 0.0
    side = str(sd).lower()
    if abs(rel) < PROJ_FLAT:
        cls, word = "", "sits on the line"
    else:
        agrees = (rel > 0) if side in ("over", "yes") else (rel < 0)
        cls = " agree" if agrees else " against"
        word = ("agrees with the " + side) if agrees else ("against the " + side)
    return (f'<div class="fn proj{cls}">projection {proj:g} vs the {ln:g} '
            f'({rel*100:+.0f}%) &mdash; {html.escape(word)} '
            f'&middot; {p["baseline"]:g} baseline &times; {p["multiplier"]:g} '
            f'for {html.escape(str(opp))}</div>')


def redzone_note(top, mk):
    """The research path in one line: which role the player is, how the
    defence handles that role, and how much of the red zone work is his."""
    if NFLRZ is None or (top.get("league") or "").upper() != "NFL":
        return ""
    if mk not in RZ_MARKETS:
        return ""
    away, home_t = _matchup_sides(top.get("matchup"))
    mine = STATS.team_of("NFL").get(top.get("player_id", ""), "") if STATS else ""
    opp = (away if mine == home_t else home_t) if mine in (away, home_t) else None
    try:
        u = NFLRZ.usage(top.get("player") or "", last=6, opp=opp)
    except Exception:
        return ""
    if not u or not u.get("games"):
        return ""

    out = []
    m = u.get("matchup")
    if m:
        # Step one of the path: find the role a defence cannot cover.
        cls = " soft" if m["soft"] else ""
        out.append(
            f'<div class="fn rz{cls}">{html.escape(m["opp"])} allows the '
            f'{_ordinal(m["rank"])}-most touchdowns to {html.escape(m["slot"])}s '
            f'({m["per_game"]:.2f} a game, {m["tds"]} in all)'
            f'{" &mdash; soft spot" if m["soft"] else ""}</div>')

    plural = "" if u["rz_touches"] == 1 else "es"
    bits = []
    if u.get("slot"):
        bits.append(html.escape(u["slot"]))
    bits.append(f'{u["rz_touches"]:g} red zone touch{plural} a game')
    if u.get("rz_share"):
        share = f'{u["rz_share"]*100:.0f}% of the team\'s'
        # A back can own the carries between the twenties and lose them at
        # the goal line. Showing both is the point.
        if u.get("of_share"):
            share += f' ({u["of_share"]*100:.0f}% between the 20s)'
        bits.append(share)
    if u.get("gl_touches"):
        bits.append(f'{u["gl_touches"]:g} inside the 5')
    bits.append(f'scored in {u["scored_in"]} of {u["games"]}')
    out.append(f'<div class="fn rz">{" &middot; ".join(bits)}</div>')
    return "".join(out)


def _hitcls(hit):
    if not hit or not hit[1]:
        return ""
    r = hit[0] / hit[1]
    return " hot" if r >= 0.6 else (" cold" if r <= 0.4 else "")


def _chip(label, avg, hit):
    if avg is None:
        return ""
    h = f'<div class="h{_hitcls(hit)}">{hit[0]}/{hit[1]}</div>' if hit else ""
    return (f'<div class="fc"><div class="k">{label}</div>'
            f'<div class="v num">{avg:g}</div>{h}</div>')


def form_block(top, mk, sd, ln):
    """The supporting detail under a play: form, splits, workload, matchup.
    Never allowed to take the board down with it -- no history, no block."""
    try:
        return _form_block(top, mk, sd, ln)
    except Exception:
        return ""


def _form_block(top, mk, sd, ln):
    c = context_for(top, mk, sd, ln)
    if not c or not c.get("games"):
        return ""
    chips = "".join([
        _chip("L5", c.get("l5"), c.get("l5_hit")),
        _chip("L10", c.get("l10"), c.get("l10_hit")),
        _chip("L20", c.get("l20"), c.get("l20_hit")),
        _chip(f"SZN {c['games']}", c.get("season_avg"), c.get("season_hit")),
    ])
    if not chips:
        return ""
    notes = []
    if c.get("min_l5") is not None:
        drift = c["min_l5"] - (c.get("min_season") or c["min_l5"])
        arrow = " &uarr;" if drift >= 1.5 else (" &darr;" if drift <= -1.5 else "")
        notes.append(f'{c["min_l5"]:g} min last 5{arrow} '
                     f'({c.get("min_season","?")} season)')
    if c.get("h2h_games") and c.get("opp_short"):
        hh = c.get("h2h_hit")
        head = f'{hh[0]}/{hh[1]}' if hh else f'{c["h2h_games"]} games'
        notes.append(f'{head} vs {html.escape(str(c["opp_short"]))} '
                     f'({c["h2h_avg"]:g} avg)')
    if c.get("split_avg") is not None and c.get("home") is not None:
        notes.append(f'{c["split_avg"]:g} {"at home" if c.get("home") else "on the road"}')
    for d in (c.get("def_rank") or [])[:2]:
        ord_ = _ordinal(d["rank"])
        notes.append(f'opponent allows the {ord_}-most {_statname(d["stat"])} '
                     f'({d["allowed"]:g}/gm)')
    note = (f'<div class="fn">{" &middot; ".join(notes)}</div>') if notes else ""
    note += (script_note(top, mk) + redzone_note(top, mk)
             + projection_note(top, mk, sd, ln))
    return (f'<div class="form"><div class="fh">Form &mdash; '
            f'{html.escape(_statname(c["stat"]))}{" vs the " + f"{ln:g}" if ln is not None else ""}'
            f'</div><div class="fg">{chips}</div>{note}</div>')


def _ordinal(n):
    if 10 <= n % 100 <= 20:
        return f"{n}th"
    return f"{n}{ {1:'st',2:'nd',3:'rd'}.get(n % 10, 'th') }".replace(" ", "")


FONTS = ("https://fonts.googleapis.com/css2?"
         "family=Barlow+Condensed:wght@500;600;700&"
         "family=Barlow:wght@400;500;600;700&display=swap")

BRAND = os.environ.get("BOARD_NAME", "BeatTheBooks")

CSS = """
:root{
  --ink:#080c12; --panel:#111823; --panel2:#0d141e; --rule:#1e2a38;
  --bone:#f0f5fa; --slate:#8a99ab; --dim:#5a6878;
  --gold:#ffc145; --lime:#44e08a; --ice:#56cdf2; --rose:#ff7a7a;
}
*{box-sizing:border-box;margin:0;padding:0}
html{-webkit-text-size-adjust:100%;scroll-behavior:smooth}
body{background:var(--ink);color:var(--bone);
  font:400 15px/1.5 Barlow,-apple-system,system-ui,sans-serif;
  padding:0 0 56px;margin:0}
.wrap{max-width:700px;margin:0 auto;padding:0 15px}
@media (prefers-reduced-motion:reduce){*,*::before,*::after{animation:none!important;transition:none!important}}
:focus-visible{outline:2px solid var(--gold);outline-offset:2px}
.num{font-variant-numeric:tabular-nums}
.form{margin-top:10px;padding-top:9px;border-top:1px solid rgba(30,42,56,.75)}
.form .fh{color:var(--dim);font-size:10px;text-transform:uppercase;
 letter-spacing:.07em;margin-bottom:6px}
.form .fg{display:grid;grid-template-columns:repeat(4,1fr);gap:6px}
.form .fc{background:var(--panel2);border:1px solid var(--rule);
 border-radius:6px;padding:5px 7px;min-width:0}
.form .fc .k{color:var(--dim);font-size:9px;text-transform:uppercase;
 letter-spacing:.05em;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.form .fc .v{font:600 15px/1.15 Barlow Condensed,sans-serif;margin-top:2px}
.form .fc .h{font-size:10px;color:var(--slate);margin-top:1px}
.form .fc .h.hot{color:var(--lime)} .form .fc .h.cold{color:var(--rose)}
.form .fn{color:var(--slate);font-size:11.5px;margin-top:7px;line-height:1.5}
.form .fn.rz{color:var(--gold);margin-top:4px}
.form .fn.rz.soft{color:#101722;background:var(--gold);border-radius:4px;
 padding:3px 8px;display:inline-block;font-weight:600}
.form .fn.proj{color:var(--ice);margin-top:4px}
.form .fn.proj.agree{color:#101722;background:var(--lime);border-radius:4px;
 padding:3px 8px;display:inline-block;font-weight:600}
.form .fn.proj.against{color:var(--rose)}
@media (max-width:420px){.form .fg{grid-template-columns:repeat(2,1fr)}}

.hero .refpx{color:var(--ice);font-size:11.5px;margin-top:4px;
 font-variant-numeric:tabular-nums}
.row .t3{color:var(--ice);font-size:10.5px;margin-top:2px;
 font-variant-numeric:tabular-nums}
"""

JS = """
var SLIP=[];
var PP={2:3,3:6,4:10,5:20,6:37.5};   // PrizePicks Power Play payouts
function amer(p){ // fair probability -> american odds you would need
  if(p<=0||p>=1) return "-";
  var d=1/p;
  return d>=2 ? "+"+Math.round((d-1)*100) : "-"+Math.round(100/(d-1));
}
function addLeg(btn){
  var f=parseFloat(btn.dataset.fair), n=btn.dataset.nm;
  if(SLIP.some(function(l){return l.n===n})) return;
  SLIP.push({f:f,n:n}); drawSlip();
}
function delLeg(i){ SLIP.splice(i,1); drawSlip(); }
function clrSlip(){ SLIP=[]; drawSlip(); }
function drawSlip(){
  var el=document.getElementById('slip');
  if(!SLIP.length){ el.hidden=true; document.body.classList.remove('hasslip'); return; }
  el.hidden=false; document.body.classList.add('hasslip');
  var legs=SLIP.map(function(l,i){
    return '<div class="leg"><b>'+l.n+'</b><span>'+(l.f*100).toFixed(1)+
      '% <button onclick="delLeg('+i+')" aria-label="remove">&times;</button></span></div>';
  }).join('');
  var comb=SLIP.reduce(function(a,l){return a*l.f;},1);
  var need=amer(comb);
  var html='<div class="ln"><span>combined chance all '+SLIP.length+' land</span><b>'+
    (comb*100).toFixed(1)+'%</b></div>'+
    '<div class="ln"><span>payout you need just to break even</span><b>'+need+'</b></div>';
  var v='';
  var n=SLIP.length;
  if(PP[n]){
    var mult=PP[n], ev=comb*mult-1;
    html+='<div class="ln"><span>PrizePicks '+n+'-pick pays</span><b>'+mult+'x</b></div>';
    v='<div class="verdict '+(ev>0?'good':'bad')+'">'+
      (ev>0
        ? 'This slip is <b>+'+(ev*100).toFixed(1)+'%</b>. Rare. Check the prices are still live.'
        : 'This slip is <b>'+(ev*100).toFixed(1)+'%</b>. Every leg is +EV on its own and the parlay still loses &mdash; the payout does not cover stacking them. Bet them separately.')
      +'</div>';
  } else {
    v='<div class="verdict bad">Each leg is +EV alone. Combining them multiplies your'+
      ' edge but multiplies the house margin faster. Singles pay better.</div>';
  }
  document.querySelector('#slip .legs').innerHTML=legs;
  document.querySelector('#slip .calc').innerHTML=html+v;
}

function filt(v,el){
  document.querySelectorAll('.chips button').forEach(b=>{
    b.classList.remove('on');b.setAttribute('aria-pressed','false')});
  el.classList.add('on');el.setAttribute('aria-pressed','true');
  document.querySelectorAll('.row,.hero').forEach(p=>{
    p.hidden = !(v==='all' || (v==='elite' ? p.dataset.elite==='1'
               : v==='mine' ? p.dataset.mine==='1'
               : v.slice(0,3)==='lg:' ? p.dataset.lg===v.slice(3)
               : p.dataset.books.indexOf('|'+v+'|')>=0));
  });
  document.querySelectorAll('.grp').forEach(g=>{
    g.hidden = !g.querySelector('.row:not([hidden])');
  });
}
// The board opens on the elite set. Everything else is one tap away, which
// matters because these get posted for other people to tail.
document.addEventListener('DOMContentLoaded', function(){
  var b = document.querySelector('.chips button');
  if (b) filt('elite', b);
});
function pop(id){
  var d=document.getElementById(id);
  if(d) d.hidden=!d.hidden;
}
"""

PRETTY = {
  "receiving_receptions":"receptions","receiving_yards":"receiving yards",
  "rushing_yards":"rushing yards","rushing_attempts":"carries",
  "passing_yards":"passing yards","passing_attempts":"pass attempts",
  "passing_completions":"completions","passing_touchdowns":"passing TD",
  "passing_interceptions":"interception","touchdowns":"anytime TD",
  "firstTouchdown":"first TD","lastTouchdown":"last TD",
  "shots_onGoal":"shots on goal","goals+assists":"a point","goals":"a goal",
  "goalie_saves":"saves","threePointersMade":"threes","assists":"an assist",
  "points":"a point","rebounds":"rebounds","blocks":"blocks","steals":"steals",
  "points+rebounds+assists":"pts + reb + ast","points+assists":"pts + ast",
  "points+rebounds":"pts + reb","rebounds+assists":"reb + ast",
}

# statID "points" is not the same stat in every sport. In this feed an NHL
# "points" prop is marketName "Any Goals" -- a goal, not a hockey point, which
# is goals+assists. Captioning it "to record a point" tells anyone tailing the
# play that an assist counts. It does not.
# PRETTY is written for "to record ___", so it uses articles. A counted bet
# needs the plural: "over 20.5 points", not "over 20.5 a point".
PRETTY_COUNT = {
  "points": "points", "goals+assists": "points", "goals": "goals",
  "assists": "assists", "rebounds": "rebounds", "blocks": "blocks",
  "steals": "steals", "touchdowns": "TDs", "passing_touchdowns": "passing TDs",
  "passing_interceptions": "interceptions", "threePointersMade": "threes",
}

PRETTY_COUNT_BY_LEAGUE = {
  "NHL": {"points": "goals"}, "AHL": {"points": "goals"},
  "SHL": {"points": "goals"}, "KHL": {"points": "goals"},
}

PRETTY_BY_LEAGUE = {
  "NHL":   {"points": "a goal"},
  "AHL":   {"points": "a goal"},
  "SHL":   {"points": "a goal"},
  "KHL":   {"points": "a goal"},
}

SPORT = {"NFL":"NFL","NCAAF":"College FB","NBA":"NBA","NCAAB":"College BB",
         "NHL":"NHL","AHL":"AHL","SHL":"SHL","KHL":"KHL","EPL":"Premier League",
         "BUNDESLIGA":"Bundesliga","LA_LIGA":"La Liga","IT_SERIE_A":"Serie A",
         "FR_LIGUE_1":"Ligue 1","MLS":"MLS","EREDIVISIE":"Eredivisie",
         "UEFA_CHAMPIONS_LEAGUE":"Champions League",
         "UEFA_EUROPA_LEAGUE":"Europa League","UFC":"UFC","WNBA":"WNBA"}


def implied(odds):
    o=float(str(odds).replace("+",""))
    return abs(o)/(abs(o)+100.0) if o<0 else 100.0/(o+100.0)


def ref_px_label(top):
    """The reference's own two quotes, as odds.

    The fair percentage is derived and cannot be checked against anything on
    a screen. These are the numbers Pinnacle is actually showing, so the
    price you are taking can be put beside the price it is judged against."""
    a, b = top.get("ref_px"), top.get("ref_px_opp")
    if not a or not b:
        return ""
    book = str(top.get("ref", "")).split(" ")[0] or "reference"
    return f"{book} {a} / {b} other side"


def bet_type_of(top):
    """ml, sp or ou, read off the oddID: points-home-game-ml-home."""
    bits = str(top.get("odd_id") or "").split("-")
    return bits[-2] if len(bits) >= 2 else ""


def say_game(player, side, line, bet_type):
    """Phrase a moneyline, spread or total the way anyone would say it."""
    s = str(side).lower()
    if bet_type == "ml":
        return "to win"
    if bet_type == "sp":
        return f"{line:+g}" if line is not None else "on the spread"
    if line is None:
        return s
    return f"{'over' if s == 'over' else 'under'} {line:g} total points"


def say(player, side, line, market, league=None, kind=None, bet_type=None):
    if kind == "game":
        return say_game(player, side, line, bet_type)
    lgk = str(league or "").upper()
    s = str(side).lower()
    if line is None or abs(line - 0.5) < 1e-9:
        mk = (PRETTY_BY_LEAGUE.get(lgk, {}).get(market)
              or PRETTY.get(market, market.replace("_", " ")))
        # "no an assist" was the old wording; the articles in PRETTY need a
        # verb in front of them on the negative side too.
        return (f"to record {mk}" if s in ("yes", "over")
                else f"not to record {mk}")
    mk = (PRETTY_COUNT_BY_LEAGUE.get(lgk, {}).get(market)
          or PRETTY_COUNT.get(market)
          or PRETTY_BY_LEAGUE.get(lgk, {}).get(market)
          or PRETTY.get(market, market.replace("_", " ")))
    return f"{'over' if s in ('over', 'yes') else 'under'} {line:g} {mk}"


def tier(ev):
    return "hi" if ev>=0.08 else ("mid" if ev>=0.04 else "lo")


ELITE_MIN_WORST = 3.0    # EV under the least generous devig, in points
ELITE_MAX_EV    = 10.0   # above this an "edge" is usually a mistake
ELITE_MIN_BOOKS = 2
# No gate on how many books price both sides. One was added on numbers that
# turned out to be an artefact: the consensus was mixing in quotes from
# other lines, and once that was fixed the ranking inverted -- the thick
# markets came out worst, not the thin ones. With the bug gone there is no
# depth effect worth gating on, so there is no gate.
ELITE_MIN_TWO_SIDED = 0


def is_elite(top, offers):
    """The plays worth singling out.

    Not a score -- a set of conditions a play has to survive. The one that
    does the real work is ev_worst: the edge has to hold up under all three
    devig methods, not just the proportional one the board prices on. A play
    that only clears on proportional is a play whose edge may be nothing but
    that method's longshot bias, which is the bias today's settled plays
    show. A huge EV is capped out because at that size it is almost always a
    stale line or a mispriced market rather than value, and a lone quote
    with nothing to cross-check against does not qualify."""
    # A consensus of several books is a better reference than the one book
    # this used to insist on, so it qualifies. What does not is the
    # one-sided fallback that still carries the vig.
    ref = str(top.get("ref", ""))
    if not ("consensus of" in ref or "2-sided" in ref):
        return False
    if len(offers) < ELITE_MIN_BOOKS:
        return False
    ev = top.get("ev")
    if ev is None or ev * 100 > ELITE_MAX_EV:
        return False
    worst = top.get("ev_worst")
    if worst is None or worst * 100 < ELITE_MIN_WORST:
        return False
    if ELITE_MIN_TWO_SIDED:
        nb = top.get("n_books")
        if nb is not None and int(nb) < ELITE_MIN_TWO_SIDED:
            return False
    return True


def grade(top, offers):
    """A letter you can read at a glance. EV is most of it; the rest is how
    much we trust the fair price it was measured against."""
    pts = top["ev"] * 100
    ref = str(top.get("ref",""))
    n   = len(offers)
    fair = top["fair_p"]

    # confidence adjustments -- a big EV against a shaky fair price is not an A
    if "2-sided" not in ref:        pts -= 2.5     # one-sided still carries vig
    if "circa" in ref:              pts -= 0.5     # sharp, but thinner than Pinnacle
    if n == 1:                      pts -= 1.5     # nobody to cross-check against
    elif n >= 5:                    pts += 0.7
    if fair < 0.33 or fair > 0.67:  pts -= 1.5     # longshots: small errors, big swings

    # How much of the edge survives the least generous devig. An edge that
    # evaporates under power or Shin was probably never there.
    worst = top.get("ev_worst")
    if worst is not None:
        lost = pts - worst * 100
        if lost > 4:    pts -= 3.0
        elif lost > 2:  pts -= 1.5
        elif lost <= 0.5: pts += 0.8

    if pts >= 9:   return "A+", "Big edge, well corroborated"
    if pts >= 6.5: return "A",  "Strong edge"
    if pts >= 4.5: return "B",  "Solid, ordinary edge"
    if pts >= 2.5: return "C",  "Thin. Fine in volume, skip if choosing"
    return "D", "Marginal. Only worth it at scale"


def group(rows):
    g={}
    for r in rows:
        side,ln=str(r["side"]).lower(),r["line"]
        if side in ("yes","over") and (ln is None or abs(ln-0.5)<1e-9): side,ln="over",0.5
        elif side in ("no","under") and (ln is None or abs(ln-0.5)<1e-9): side,ln="under",0.5
        g.setdefault((r["player"],r["market"],side,ln),[]).append(r)
    out=[(k,sorted(v,key=lambda r:-r["ev"])) for k,v in g.items()]
    out.sort(key=lambda kv:-kv[1][0]["ev"])
    return out


def ladder(offers, fair):
    probs=[implied(o["price"]) for o in offers]
    lo,hi=min(probs),fair
    pad=max((hi-lo)*0.22,0.004); a,b=lo-pad,hi+pad*0.6; span=max(b-a,1e-6)
    x=lambda p: max(2,min(98,(p-a)/span*100))
    fx=x(fair)
    out=[f'<div class="trk" role="img" aria-label="book prices against a fair mark of '
         f'{fair*100:.1f} percent"><i class="zone" style="width:{fx:.1f}%"></i>'
         f'<i class="fair" style="left:{fx:.1f}%"></i>']
    for o,p in sorted(zip(offers,probs),key=lambda t:-t[1]):
        out.append(f'<i class="{"dot best" if o is offers[0] else "dot"}" '
                   f'style="left:{x(p):.1f}%" title="{html.escape(o["venue"])} '
                   f'{html.escape(str(o["price"]))}"></i>')
    out.append(f'</div><div class="trkl num"><span>{lo*100:.1f}%</span>'
               f'<span class="fl">fair {fair*100:.1f}%</span></div>')
    return "".join(out)


def render(rows, unit, leagues, feed_errors=None):
    now=datetime.now()
    groups=group(rows)
    allbooks=sorted({r["venue"] for r in rows})
    best=max((r["ev"] for r in rows),default=0)*100
    n_mine=sum(1 for _,o in groups if any(x.get("mine") for x in o))
    lgs=sorted({r.get("league") for r in rows if r.get("league")})

    p=[f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="dark"><title>{html.escape(BRAND)}</title>
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="{FONTS}"><style>{CSS}</style></head><body>"""]

    # ---------- masthead
    p.append(f"""<style>
.top{{background:linear-gradient(170deg,#16212f 0%,#0b1019 70%);
 border-bottom:1px solid var(--rule);padding:24px 0 18px;margin-bottom:4px}}
.brand{{font:700 32px/.94 Barlow Condensed,sans-serif;letter-spacing:-.02em;
 text-transform:uppercase}}
.brand .b{{color:var(--gold)}}
.tag{{color:var(--slate);font-size:13px;margin-top:7px;max-width:46ch}}
.when{{color:var(--dim);font-size:12px;margin-top:10px}}
.when b{{color:var(--lime)}}
.when a{{color:var(--slate);text-decoration:none;border-bottom:1px solid var(--rule)}}
.when a:hover{{color:var(--ink)}}
.strip{{display:grid;grid-template-columns:repeat(4,1fr);gap:1px;background:var(--rule);
 border:1px solid var(--rule);border-radius:4px;margin-top:16px;overflow:hidden}}
.strip div{{background:var(--panel);padding:11px 12px}}
.strip .v{{font:600 23px/1 Barlow Condensed,sans-serif}}
.strip .k{{color:var(--dim);font-size:11px;margin-top:4px}}
.strip .g .v{{color:var(--gold)}} .strip .l .v{{color:var(--lime)}}
</style>
<div class="top"><div class="wrap">
  <div class="brand">Beat<span class="b">The</span>Books</div>
  <div class="tag">Where the books disagree with Pinnacle. Fair prices devigged
   two-sided from the sharpest line in the world.</div>
  <div class="when"><b>&#9679;</b> {now.strftime('%A %-d %B, %-I:%M %p')}
   &middot; <a href="results.html">how the settled plays did &rarr;</a></div>
  <div class="strip num">
    <div><div class="v">{len(groups)}</div><div class="k">bets</div></div>
    <div><div class="v">{len(rows)}</div><div class="k">prices</div></div>
    <div class="l"><div class="v">{n_mine}</div><div class="k">Texas</div></div>
    <div class="g"><div class="v">{best:.1f}%</div><div class="k">best edge</div></div>
  </div>
</div></div>""")

    # ---------- how it reads
    p.append("""<style>
.key{display:flex;gap:7px;flex-wrap:wrap;margin:16px 0 4px;font-size:11.5px;
 color:var(--dim)}
.key span{display:flex;align-items:center;gap:5px;border:1px solid var(--rule);
 border-radius:3px;padding:4px 8px}
.key i{width:9px;height:9px;border-radius:50%;display:inline-block}
</style><div class="wrap"><div class="key">
<span><i style="background:var(--ice)"></i>Pinnacle's fair price</span>
<span><i style="background:var(--gold)"></i>best book</span>
<span>&#9733; bettable in Texas</span>
<span>left of the mark = you're being overpaid</span>
</div></div>""")

    # ---------- filters
    p.append("""<style>
.chips{display:flex;gap:6px;flex-wrap:wrap;margin:14px 0 20px}
.chips button{background:var(--panel);color:var(--slate);border:1px solid var(--rule);
 border-radius:3px;padding:6px 12px;font:600 12px Barlow Condensed,sans-serif;
 letter-spacing:.05em;text-transform:uppercase;cursor:pointer}
.chips button.on{background:var(--gold);border-color:var(--gold);color:#101722}
.chips .sep{width:1px;background:var(--rule);margin:2px 4px}
</style>""")
    n_elite = sum(1 for _, o in groups if is_elite(o[0], o))
    p.append('<div class="wrap"><div class="chips">'
             f'<button class="on" aria-pressed="true" onclick="filt(\'elite\',this)">'
             f'&#9889; Elite {n_elite}</button>'
             f'<button aria-pressed="false" onclick="filt(\'all\',this)">All {len(groups)}</button>'
             f'<button aria-pressed="false" onclick="filt(\'mine\',this)">&#9733; Texas {n_mine}</button>'
             '<i class="sep"></i>')
    for lg in lgs:
        n=sum(1 for _,o in groups if o[0].get("league")==lg)
        p.append(f'<button aria-pressed="false" onclick="filt(\'lg:{lg}\',this)">'
                 f'{html.escape(SPORT.get(lg,lg))} {n}</button>')
    p.append('<i class="sep"></i>')
    for b in allbooks[:7]:
        p.append(f'<button aria-pressed="false" onclick="filt(\'{b}\',this)">{html.escape(b)}</button>')
    p.append("</div></div>")

    if not groups and feed_errors:
        # An empty board because the feed broke looks identical to an empty
        # board because nothing qualified, and for two days in December it
        # was the first one while the page cheerfully said the second. Say
        # which it is.
        p.append(f"""<div class="wrap"><div style="border:1px solid var(--rose);
        border-radius:5px;padding:50px 24px;text-align:center;color:var(--slate);
        line-height:1.8"><b style="display:block;color:var(--rose);
        font:600 20px Barlow Condensed,sans-serif;margin-bottom:8px">
        The odds feed did not answer</b>This board is empty because the data
        did not arrive, not because nothing qualified.<br>
        Failed: {html.escape(', '.join(feed_errors))}.<br>
        Check the API key before reading anything into the blank page.
        </div></div>""")
    elif not groups:
        p.append("""<div class="wrap"><div style="border:1px solid var(--rule);
        border-radius:5px;padding:50px 24px;text-align:center;color:var(--slate);
        line-height:1.8"><b style="display:block;color:var(--bone);
        font:600 20px Barlow Condensed,sans-serif;margin-bottom:8px">
        No mispriced bets right now</b>That is the normal result most of the time.<br>
        Nothing here is a reason to lower the bar.</div></div>""")

    # ---------- hero: the best few, in full
    p.append("""<style>
.sect{font:600 13px Barlow Condensed,sans-serif;letter-spacing:.12em;
 text-transform:uppercase;color:var(--dim);margin:26px 0 10px;
 display:flex;align-items:center;gap:10px}
.sect::after{content:"";flex:1;height:1px;background:var(--rule)}
.hero{background:var(--panel);border:1px solid var(--rule);border-radius:6px;
 padding:15px 16px;margin-bottom:10px;border-left:3px solid var(--lime)}
.hero .nm{font:600 20px/1.15 Barlow Condensed,sans-serif}
.hero .bet{color:var(--bone);font-size:15px;margin-top:2px}
.hero .gm{color:var(--dim);font-size:11.5px;margin-top:5px;letter-spacing:.04em;
 text-transform:uppercase}
.trk{position:relative;height:28px;margin-top:14px;border-bottom:1px solid var(--rule)}
.zone{position:absolute;left:0;top:9px;height:11px;border-radius:1px;
 background:linear-gradient(90deg,rgba(68,224,138,.22),rgba(68,224,138,.03))}
.fair{position:absolute;top:1px;bottom:0;width:2px;background:var(--ice);
 transform:translateX(-1px)}
.fair::after{content:"";position:absolute;top:-3px;left:-3px;width:8px;height:8px;
 background:var(--ice);transform:rotate(45deg)}
.dot{position:absolute;top:11px;width:8px;height:8px;border-radius:50%;
 background:var(--slate);transform:translateX(-4px)}
.dot.best{width:13px;height:13px;top:8px;background:var(--gold);
 transform:translateX(-6.5px);box-shadow:0 0 0 3px rgba(255,193,69,.2)}
.trkl{display:flex;justify-content:space-between;color:var(--dim);font-size:11px;
 margin-top:5px}.trkl .fl{color:var(--ice)}
.take{display:flex;align-items:baseline;gap:9px;margin-top:13px;flex-wrap:wrap}
.take .ev{font:700 28px/1 Barlow Condensed,sans-serif;color:var(--lime)}
.take .px{font:600 18px/1 Barlow Condensed,sans-serif}
.take .at{color:var(--slate);font-size:13.5px}.take .at b{color:var(--bone)}
.more{margin-top:11px;display:grid;grid-template-columns:1fr auto;gap:3px 14px;
 font-size:12.5px;color:var(--slate)}
.more .p{text-align:right;color:var(--bone)}
.more .h{grid-column:1/-1;color:var(--dim);font-size:10.5px;letter-spacing:.07em;
 text-transform:uppercase;margin-bottom:2px}
.spread{margin-top:9px;font-size:12px;color:var(--gold)}
.gr{display:inline-flex;align-items:center;justify-content:center;min-width:30px;
 height:22px;border-radius:3px;font:700 13px Barlow Condensed,sans-serif;
 letter-spacing:.02em;padding:0 6px}
.gr.A\\+,.grAp{background:var(--lime);color:#06130c}
.grA{background:rgba(68,224,138,.18);color:var(--lime);border:1px solid rgba(68,224,138,.4)}
.grB{background:rgba(255,193,69,.16);color:var(--gold);border:1px solid rgba(255,193,69,.35)}
.grC{background:rgba(138,153,171,.14);color:var(--slate);border:1px solid var(--rule)}
.grD{background:transparent;color:var(--dim);border:1px solid var(--rule)}
.gwhy{color:var(--dim);font-size:11.5px;margin-top:6px}
.addbtn{margin-top:11px;background:transparent;color:var(--gold);
 border:1px solid rgba(255,193,69,.4);border-radius:3px;padding:6px 12px;
 font:600 12px Barlow Condensed,sans-serif;letter-spacing:.05em;
 text-transform:uppercase;cursor:pointer}
.addbtn:hover{background:rgba(255,193,69,.1)}
#slip{position:fixed;left:0;right:0;bottom:0;background:#0d1520;
 border-top:2px solid var(--gold);padding:12px 15px calc(12px + env(safe-area-inset-bottom));
 z-index:50;box-shadow:0 -10px 30px rgba(0,0,0,.5)}
#slip .in{max-width:700px;margin:0 auto}
#slip .hd{display:flex;justify-content:space-between;align-items:baseline;
 margin-bottom:8px}
#slip .ti{font:700 15px Barlow Condensed,sans-serif;letter-spacing:.07em;
 text-transform:uppercase}
#slip .clr{background:none;border:0;color:var(--dim);font-size:12px;cursor:pointer;
 font-family:inherit;text-decoration:underline}
#slip .legs{max-height:120px;overflow-y:auto;margin-bottom:9px}
#slip .leg{display:flex;justify-content:space-between;gap:10px;font-size:12.5px;
 color:var(--slate);padding:3px 0}
#slip .leg b{color:var(--bone);font-weight:500}
#slip .leg button{background:none;border:0;color:var(--rose);cursor:pointer;
 font-size:15px;line-height:1;padding:0 2px}
#slip .calc{border-top:1px solid var(--rule);padding-top:9px;font-size:13px}
#slip .ln{display:flex;justify-content:space-between;padding:2px 0;color:var(--slate)}
#slip .ln b{color:var(--bone);font-variant-numeric:tabular-nums}
#slip .verdict{margin-top:8px;padding:8px 10px;border-radius:3px;font-size:12.5px;
 line-height:1.5}
#slip .bad{background:rgba(255,122,122,.12);border:1px solid rgba(255,122,122,.3);
 color:#ffb3b3}
#slip .good{background:rgba(68,224,138,.12);border:1px solid rgba(68,224,138,.3);
 color:#9bf0c4}
body.hasslip{padding-bottom:300px}

</style>""")

    HERO = 4
    # Lead with elite plays. The board opens filtered to them, so heroes
    # chosen on EV alone would leave the top of the page blank.
    elite_first = [g for g in groups if is_elite(g[1][0], g[1])]
    heroes = (elite_first or groups)[:HERO]
    if groups:
        p.append('<div class="wrap"><div class="sect">Best on the board</div>')
    for (pl,mk,sd,ln),offers in heroes:
        top=offers[0]; ev=top["ev"]*100
        lg=(top.get("league") or "")
        gl,gw=grade(top,offers); gcls=("Ap" if gl=="A+" else gl)
        star="&#9733; " if top.get("mine") else ""
        mine="1" if any(o.get("mine") for o in offers) else "0"
        elite="1" if is_elite(top, offers) else "0"
        books="|"+"|".join(o["venue"] for o in offers)+"|"
        p.append(f"""<div class="hero" data-elite="{elite}" data-mine="{mine}" data-books="{html.escape(books)}"
   data-lg="{html.escape(top.get('league','') or '')}">
  <div class="nm">{html.escape(pl)}</div>
  <div class="bet">{html.escape(say(pl,sd,ln,mk,lg,top.get('kind'),bet_type_of(top)))}</div>
  <div class="gm">{html.escape(SPORT.get(top.get('league',''),top.get('league','')))}
    &middot; {html.escape(top.get('matchup',''))}
    &middot; {len(offers)} book{'s' if len(offers)!=1 else ''}</div>
  <div class="refpx">{html.escape(ref_px_label(top))}</div>
  {ladder(offers, top['fair_p'])}
  <div class="take"><span class="ev num">+{ev:.1f}%</span>
    <span class="gr gr{gcls}">{gl}</span>
    <span class="px num">{html.escape(str(top['price']))}</span>
    <span class="at">at <b>{star}{html.escape(top['venue'])}</b>
      &middot; stake ${unit:,.0f}</span></div>
  <div class="gwhy">{html.escape(gw)}</div>
  {form_block(top, mk, sd, ln)}""")
        if len(offers)>1:
            p.append('<div class="more"><div class="h">same bet elsewhere</div>')
            for o in offers[1:7]:
                s2="&#9733; " if o.get("mine") else ""
                p.append(f'<div>{s2}{html.escape(o["venue"])}</div><div class="p num">'
                         f'{html.escape(str(o["price"]))} &middot; +{o["ev"]*100:.1f}%</div>')
            p.append("</div>")
            g=(top["ev"]-offers[-1]["ev"])*100
            if g>=1:
                p.append(f'<div class="spread">{g:.1f} pts of edge between the best and '
                         f'worst price here</div>')
        p.append("</div>")
    if groups: p.append("</div>")

    # ---------- the rest, grouped by sport, one line each
    p.append("""<style>
.grp{margin-top:22px}
.ghd{display:flex;align-items:baseline;justify-content:space-between;
 padding:0 0 7px;border-bottom:1px solid var(--rule)}
.ghd .n{font:600 16px Barlow Condensed,sans-serif;letter-spacing:.05em;
 text-transform:uppercase}
.ghd .c{color:var(--dim);font-size:11.5px}
.row{display:grid;grid-template-columns:34px 48px 1fr auto;gap:9px;align-items:center;
 padding:10px 0;border-bottom:1px solid rgba(30,42,56,.55);cursor:pointer}
.row:last-child{border-bottom:0}
.row .e{font:700 16px/1 Barlow Condensed,sans-serif;text-align:right}
.row.hi .e{color:var(--lime)} .row.mid .e{color:var(--gold)} .row.lo .e{color:var(--slate)}
.row .t{min-width:0}
.row .t1{font-size:14.5px;font-weight:500;white-space:nowrap;overflow:hidden;
 text-overflow:ellipsis}
.row .t2{color:var(--dim);font-size:11.5px;margin-top:1px;white-space:nowrap;
 overflow:hidden;text-overflow:ellipsis}
.row .r{text-align:right;white-space:nowrap}
.row .r .pp{font:600 14px Barlow Condensed,sans-serif}
.row .r .bb{color:var(--dim);font-size:10.5px;text-transform:uppercase;
 letter-spacing:.05em}
.exp{padding:2px 0 14px;border-bottom:1px solid rgba(30,42,56,.55)}
</style>""")

    # Not groups[HERO:]. The heroes come from the elite subset, so slicing
    # the full list by the same count skips the top-ranked non-elite plays
    # instead of the ones already shown. With 7 bets and 1 elite that hid
    # three plays, the best edge on the board among them.
    _shown={k for k,_ in heroes}
    rest=[g for g in groups if g[0] not in _shown]
    bysport={}
    for g in rest:
        bysport.setdefault(g[1][0].get("league","?"),[]).append(g)
    order=sorted(bysport, key=lambda k:-len(bysport[k]))

    if rest:
        p.append('<div class="wrap"><div class="sect">Everything else</div>')
    for lg in order:
        gs=bysport[lg]
        p.append(f'<div class="grp"><div class="ghd"><span class="n">'
                 f'{html.escape(SPORT.get(lg,lg))}</span>'
                 f'<span class="c">{len(gs)} bets</span></div>')
        for i,((pl,mk,sd,ln),offers) in enumerate(gs):
            top=offers[0]; ev=top["ev"]*100
            gl,gw=grade(top,offers); gcls=("Ap" if gl=="A+" else gl)
            star="&#9733;" if top.get("mine") else ""
            mine="1" if any(o.get("mine") for o in offers) else "0"
            books="|"+"|".join(o["venue"] for o in offers)+"|"
            rid=f"x{lg}{i}"
            p.append(f"""<div class="row {tier(top['ev'])}" data-mine="{mine}"
   data-books="{html.escape(books)}" data-lg="{html.escape(lg)}"
   data-elite="{'1' if is_elite(top, offers) else '0'}"
   data-fair="{top['fair_p']:.5f}" data-px="{html.escape(str(top['price']))}"
   data-nm="{html.escape(pl)} {html.escape(say(pl,sd,ln,mk,lg,top.get('kind'),bet_type_of(top)))}"
   onclick="pop('{rid}')">
  <div><span class="gr gr{gcls}">{gl}</span></div>
  <div class="e num">+{ev:.1f}%</div>
  <div class="t"><div class="t1">{html.escape(pl)} &middot;
     {html.escape(say(pl,sd,ln,mk,lg,top.get('kind'),bet_type_of(top)))}</div>
    <div class="t2">{html.escape(top.get('matchup',''))} &middot; fair
      {top['fair_p']*100:.1f}% &middot; {len(offers)} book{'s' if len(offers)!=1 else ''}</div>
    <div class="t3">{html.escape(ref_px_label(top))}</div></div>
  <div class="r"><div class="pp num">{html.escape(str(top['price']))}</div>
    <div class="bb">{star} {html.escape(top['venue'])}</div></div>
</div>
<div class="exp" id="{rid}" hidden>
  <div class="gwhy">Grade {gl} &mdash; {html.escape(gw)}</div>
  {ladder(offers, top['fair_p'])}
  <button class="addbtn" onclick="event.stopPropagation();addLeg(this)"
    data-fair="{top['fair_p']:.5f}" data-nm="{html.escape(pl)} {html.escape(say(pl,sd,ln,mk,lg,top.get('kind'),bet_type_of(top)))}"
    >+ add to slip</button>
  {form_block(top, mk, sd, ln)}""")
            if len(offers)>1:
                p.append('<div class="more"><div class="h">same bet elsewhere</div>')
                for o in offers[1:7]:
                    s2="&#9733; " if o.get("mine") else ""
                    p.append(f'<div>{s2}{html.escape(o["venue"])}</div>'
                             f'<div class="p num">{html.escape(str(o["price"]))} '
                             f'&middot; +{o["ev"]*100:.1f}%</div>')
                p.append("</div>")
            p.append("</div>")
        p.append("</div>")
    if rest: p.append("</div>")

    # ---------- rules
    p.append(f"""<style>
.rules{{margin-top:36px;border-top:2px solid var(--gold);padding-top:17px;
 color:var(--slate);font-size:13px;line-height:1.65;max-width:62ch}}
.rules h2{{font:600 15px Barlow Condensed,sans-serif;color:var(--bone);
 letter-spacing:.08em;text-transform:uppercase;margin-bottom:10px}}
.rules p{{margin-bottom:11px}} .rules b{{color:var(--bone);font-weight:600}}
.stamp{{color:var(--dim);font-size:11px;margin-top:18px}}
</style>
<div class="wrap"><div class="rules">
<h2>Before you tap anything</h2>
<p><b>An edge is not a lock.</b> A bet at +13% still loses more often than it wins
when the fair price is under half. You're being paid more than it's worth. That is
all it says about tonight.</p>
<p><b>Same stake every time.</b> ${unit:,.0f} on each. Betting more on the ones you
like best is how a real edge turns into a losing month.</p>
<p><b>Check the price before you take it.</b> These move and this page does not. If
your screen shows worse than the board, the edge has already gone.</p>
<p><b>Watch the depth on exchanges.</b> Novig and ProphetX are people betting each
other. A price can be real for $200 and gone after. Type your stake in and watch
whether the number holds before you confirm.</p>
<div class="stamp num">{html.escape(BRAND)} &middot; built
{now.strftime('%-d %b %Y, %-I:%M %p')} &middot; fair prices from Pinnacle and Circa,
two-sided devigged &middot; not advice</div>
</div></div>
<div id="slip" hidden><div class="in">
  <div class="hd"><span class="ti">Slip grader</span>
    <button class="clr" onclick="clrSlip()">clear</button></div>
  <div class="legs"></div><div class="calc"></div>
</div></div>
<script>{JS}</script></body></html>""")
    return "\n".join(p)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
            formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--leagues",
        default="NFL,NBA,NHL,NCAAF,EPL,BUNDESLIGA,MLS,UFC,NCAAB")
    ap.add_argument("--out", default=str(Path.home() / "plays.html"))
    ap.add_argument("--min-ev", type=float, default=2.0)
    ap.add_argument("--markets", choices=["both", "props", "game"],
                    default="both",
                    help="player props, game markets, or both")
    ap.add_argument("--two-sided-only", action="store_true",
                    help="only plays priced off a two-sided devig of Pinnacle or Circa")
    ap.add_argument("--max-ev", type=float, default=15.0)
    ap.add_argument("--max-stale", type=float, default=45.0)
    ap.add_argument("--max-events", type=int, default=12,
                    help="games per league; lower this if you are burning quota")
    ap.add_argument("--unit", type=float, default=10.0)
    ap.add_argument("--top", type=int, default=80)
    ap.add_argument("--mine", action="store_true",
                    help="only venues you can legally use from Texas")
    ap.add_argument("--all-leagues", action="store_true",
                    help="ask the API which leagues your key has and scan every "
                         "one that has games today. Beats hardcoding a list that "
                         "breaks when a season ends.")
    ap.add_argument("--sports", help="with --all-leagues, limit to these sportIDs, "
                                     "e.g. FOOTBALL,BASKETBALL,HOCKEY")
    ap.add_argument("--devig", default="shin",
                    choices=["shin", "power", "proportional"],
                    help="how to strip vig off the reference pair. shin is "
                         "the default because proportional overstates "
                         "longshots; proportional is kept to reproduce old "
                         "numbers.")
    ap.add_argument("--skip-leagues", default="",
                    help="leagues to drop after the list is settled, e.g. NHL. "
                         "Applies to --all-leagues too, which is the point: "
                         "discovery hands back everything the key can see, and "
                         "a league the record says we should not be betting has "
                         "to come back off somewhere.")
    ap.add_argument("--from-raw")
    ap.add_argument("--sleep", type=float, default=1.2,
                    help="seconds between API calls")
    ap.add_argument("--key")
    args = ap.parse_args()

    E = load_edge()
    E.DEVIG = args.devig
    skip = {l.strip().upper() for l in args.skip_leagues.split(",") if l.strip()}
    leagues = [l.strip().upper() for l in args.leagues.split(",") if l.strip()
               and l.strip().upper() not in skip]

    payloads = []
    feed_errors = []
    if args.from_raw:
        import glob, json
        for f in sorted(glob.glob(os.path.join(os.path.expanduser(args.from_raw), "*.json"))):
            try:
                payloads.append(("", json.loads(Path(f).read_text())))
            except Exception:
                pass
    else:
        key = E.read_key(args.key)
        import time
        if args.all_leagues:
            sports = ({s.strip().upper() for s in args.sports.split(",")}
                      if args.sports else None)
            try:
                leagues = [l for l in E.discover(key, sports) if l not in skip]
                print(f"  {len(leagues)} leagues on this key: {','.join(leagues)}")
                if skip:
                    print(f"  skipping: {','.join(sorted(skip))}")
            except Exception as e:
                print(f"  league discovery failed ({e}); using the default list",
                      file=sys.stderr)
        skipped = []
        for lg in leagues:
            try:
                pl = E.api(key, leagueID=lg, oddsAvailable="true",
                           limit=str(args.max_events))
                n = len(pl.get("data") or [])
                if n:
                    payloads.append((lg, pl))
                    print(f"  {lg:<24} {n} events")
                else:
                    skipped.append(lg)
            except RuntimeError as e:
                skipped.append(f"{lg}(err)")
                feed_errors.append(lg)
            time.sleep(args.sleep)
        if skipped:
            print(f"  no games today: {', '.join(skipped)}")

    seen = {}
    for lg, p in payloads:
        tgt = E.TX_VENUES if args.mine else ["all"]
        for r in E.find_edges(p, tgt, args.min_ev / 100.0,
                              args.max_ev / 100.0, args.max_stale,
                              None, True, 0.25, 0.75,
                              markets=args.markets,
                              two_sided_only=args.two_sided_only):
            side = str(r["side"]).lower()
            ln = r["line"]
            if side in ("yes", "over") and (ln is None or abs(ln - 0.5) < 1e-9):
                side, ln = "over", 0.5
            elif side in ("no", "under") and (ln is None or abs(ln - 0.5) < 1e-9):
                side, ln = "under", 0.5
            r["league"] = lg
            seen[(r["player"], r["market"], ln, side, r["venue"])] = r

    rows = sorted(seen.values(), key=lambda r: -r["ev"])[:args.top]
    out = Path(os.path.expanduser(args.out))
    out.write_text(render(rows, args.unit, ",".join(leagues),
                          feed_errors=feed_errors), encoding="utf-8")
    print(f"\nwrote {len(rows)} plays to {out}")
    print(f"open it with:  xdg-open {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
