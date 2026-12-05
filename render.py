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


FONTS = ("https://fonts.googleapis.com/css2?"
         "family=Barlow+Condensed:wght@400;500;600;700&"
         "family=Barlow:wght@400;500;600&display=swap")

CSS = """
:root{
  --ground:#0e1620; --panel:#14202c; --rule:#223040;
  --bone:#eaf0f6; --slate:#8696a8; --dim:#5d6d7e;
  --sodium:#ffb42e;        /* live price, the lit numeral on a tote board */
  --cold:#4fc3e8;          /* the fair line: cool, fixed, not yours */
  --green:#5fd39b;
}
*{box-sizing:border-box;margin:0;padding:0}
html{-webkit-text-size-adjust:100%}
body{background:var(--ground);color:var(--bone);
  font:400 15px/1.5 Barlow,-apple-system,system-ui,sans-serif;
  padding:22px 15px 48px;max-width:680px;margin:0 auto}
@media (prefers-reduced-motion:reduce){*,*::before,*::after{animation:none!important;transition:none!important}}
:focus-visible{outline:2px solid var(--sodium);outline-offset:2px}
.cond{font-family:Barlow Condensed,Barlow,sans-serif}
.num{font-variant-numeric:tabular-nums}
"""

JS = """
function filt(v,el){
  document.querySelectorAll('.filters button').forEach(b=>{
    b.classList.remove('on'); b.setAttribute('aria-pressed','false');});
  el.classList.add('on'); el.setAttribute('aria-pressed','true');
  document.querySelectorAll('.bet').forEach(p=>{
    var show = v==='all'
             ? true
             : v==='mine' ? p.dataset.mine==='1'
             : v.slice(0,3)==='lg:' ? p.dataset.lg===v.slice(3)
             : p.dataset.books.indexOf('|'+v+'|')>=0;
    p.hidden = !show;
  });
}
"""

PRETTY = {
    "receiving_receptions":"receptions","receiving_yards":"receiving yards",
    "rushing_yards":"rushing yards","rushing_attempts":"carries",
    "passing_yards":"passing yards","passing_attempts":"pass attempts",
    "passing_completions":"completions","passing_touchdowns":"passing TD",
    "passing_interceptions":"interception","touchdowns":"anytime TD",
    "firstTouchdown":"first TD","lastTouchdown":"last TD",
    "shots_onGoal":"shots on goal","goals+assists":"a point",
    "goalie_saves":"saves","threePointersMade":"threes","assists":"an assist",
    "points":"a point","rebounds":"rebounds",
    "points+rebounds+assists":"pts + reb + ast",
}


LEAGUES_URL = "https://api.sportsgameodds.com/v2/leagues/"

# Sports worth scanning. NON_SPORTS (politics, TV, weather) is excluded by
# default: Pinnacle doesn't price them, so there is no sharp reference and
# the EV number would be meaningless.
SCAN_SPORTS = {"FOOTBALL","BASKETBALL","HOCKEY","SOCCER","BASEBALL",
               "TENNIS","GOLF","MMA","HANDBALL"}


def discover(key, sports=None):
    """Ask the API which leagues this key actually has. No guessing at IDs."""
    import urllib.request as _u
    req = _u.Request(f"{LEAGUES_URL}?apiKey={key}",
                     headers={"Accept":"application/json","User-Agent":"board/1.0"})
    with _u.urlopen(req, timeout=40) as r:
        data = json.load(r)
    want = sports or SCAN_SPORTS
    out = []
    for row in (data.get("data") or []):
        if row.get("enabled") is False:
            continue
        if row.get("sportID") in want and row.get("leagueID"):
            out.append(row["leagueID"])
    return sorted(set(out))


def implied(odds):
    o = float(str(odds).replace("+",""))
    return abs(o)/(abs(o)+100.0) if o < 0 else 100.0/(o+100.0)


def phrase(player, side, line, market):
    """Say the bet the way a person would say it out loud."""
    mk = PRETTY.get(market, market.replace("_"," "))
    s = str(side).lower()
    if line is None or abs(line-0.5) < 1e-9:
        if s in ("yes","over"):  return player, f"scores {mk}" if "TD" in mk else f"records {mk}"
        return player, f"no {mk}"
    word = "over" if s in ("over","yes") else "under"
    return player, f"{word} {line:g} {mk}"


def group(rows):
    g = {}
    for r in rows:
        side, ln = str(r["side"]).lower(), r["line"]
        if side in ("yes","over") and (ln is None or abs(ln-0.5) < 1e-9): side, ln = "over", 0.5
        elif side in ("no","under") and (ln is None or abs(ln-0.5) < 1e-9): side, ln = "under", 0.5
        g.setdefault((r["player"], r["market"], side, ln), []).append(r)
    out = [(k, sorted(v, key=lambda r: -r["ev"])) for k, v in g.items()]
    out.sort(key=lambda kv: -kv[1][0]["ev"])
    return out


def ladder(offers, fair_p):
    """Books plotted by implied probability. Left of the fair mark = your edge."""
    probs = [implied(o["price"]) for o in offers]
    lo, hi = min(probs), fair_p
    pad = max((hi-lo)*0.22, 0.004)
    a, b = lo-pad, hi+pad*0.6
    span = max(b-a, 1e-6)
    def x(p): return max(1.5, min(98.5, (p-a)/span*100))

    fx = x(fair_p)
    pieces = [f'<div class="track" role="img" aria-label="prices against a fair mark '
              f'at {fair_p*100:.1f} percent">',
              f'<i class="edgezone" style="width:{fx:.2f}%"></i>',
              f'<i class="fairmark" style="left:{fx:.2f}%"></i>']
    seen = set()
    for o, p in sorted(zip(offers, probs), key=lambda t:-t[1]):
        px = round(x(p), 2)
        k = round(px, 0)
        cls = "tick best" if o is offers[0] else "tick"
        pieces.append(f'<i class="{cls}" style="left:{px:.2f}%" title="{html.escape(o["venue"])} '
                      f'{html.escape(str(o["price"]))}"></i>')
        seen.add(k)
    pieces.append("</div>")
    pieces.append(f'<div class="scale cond num"><span>{lo*100:.1f}%</span>'
                  f'<span class="fairlbl">fair {fair_p*100:.1f}%</span></div>')
    return "".join(pieces)


def render(rows, unit, leagues):
    now = datetime.now()
    groups = group(rows)
    n_books = len({r["venue"] for r in rows})
    best = max((r["ev"] for r in rows), default=0)*100
    allbooks = sorted({r["venue"] for r in rows})
    n_mine = sum(1 for _, o in groups if any(x.get("mine") for x in o))
    lgs = sorted({r.get("league") for r in rows if r.get("league")})
    mast = lgs[0] if len(lgs) == 1 else ("all sports" if len(lgs) > 3 else " / ".join(lgs))
    mast = mast or leagues

    p = [f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="dark">
<title>{html.escape(leagues)} board</title>
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="{FONTS}">
<style>{CSS}</style></head><body>"""]

    # ---- masthead: the board's own identity, stated once
    p.append(f"""<style>
.mast{{border-bottom:2px solid var(--sodium);padding-bottom:13px;margin-bottom:6px}}
.mast h1{{font-family:Barlow Condensed,sans-serif;font-weight:700;font-size:40px;
 line-height:.95;letter-spacing:-.015em;text-transform:uppercase}}
.mast h1 em{{font-style:normal;color:var(--sodium)}}
.mast .line{{display:flex;justify-content:space-between;align-items:baseline;
 margin-top:9px;color:var(--slate);font-size:12.5px}}
.tally{{display:flex;gap:0;margin:18px 0 4px;border:1px solid var(--rule);
 border-radius:3px;overflow:hidden}}
.tally div{{flex:1;padding:10px 12px;border-right:1px solid var(--rule)}}
.tally div:last-child{{border-right:0}}
.tally .v{{font-family:Barlow Condensed,sans-serif;font-weight:600;font-size:25px;
 line-height:1}}
.tally .k{{color:var(--dim);font-size:11.5px;margin-top:3px}}
.tally .hi .v{{color:var(--sodium)}}
</style>
<div class="mast">
  <h1>{html.escape(mast)}<br><em>price board</em></h1>
  <div class="line"><span>{now.strftime('%A %-d %B, %-I:%M %p')}</span>
    <span>flat ${unit:,.0f}</span></div>
</div>
<div class="tally num">
  <div><div class="v">{len(groups)}</div><div class="k">bets</div></div>
  <div><div class="v">{len(rows)}</div><div class="k">prices</div></div>
  <div><div class="v">{n_books}</div><div class="k">books</div></div>
  <div class="hi"><div class="v">{best:.1f}%</div><div class="k">best edge</div></div>
</div>""")

    # ---- how to read it
    p.append("""<style>
.read{color:var(--slate);font-size:13.5px;line-height:1.6;margin:20px 0 4px;
 max-width:60ch}
.read strong{color:var(--bone);font-weight:600}
.read .key{display:flex;gap:16px;margin-top:11px;flex-wrap:wrap;font-size:12.5px}
.read .key span{display:flex;align-items:center;gap:6px}
.swatch{width:11px;height:11px;border-radius:2px;display:inline-block}
</style>
<p class="read">Each bar below is one bet. The <strong>blue mark</strong> is what
Pinnacle says it's really worth, with the juice stripped out. Every
<strong>amber dot</strong> is a book — and the further left of the mark a dot sits,
the more that book is overpaying you. Take the leftmost one.
<span class="key">
  <span><i class="swatch" style="background:var(--cold)"></i>fair price</span>
  <span><i class="swatch" style="background:var(--sodium)"></i>best book</span>
  <span><i class="swatch" style="background:var(--slate)"></i>other books</span>
  <span>&#9733; available in Texas</span>
</span></p>""")

    # ---- filters
    if groups:
        p.append("""<style>
.filters{display:flex;gap:6px;flex-wrap:wrap;margin:22px 0 2px}
.filters button{background:transparent;color:var(--slate);border:1px solid var(--rule);
 border-radius:2px;padding:5px 11px;font:500 12.5px Barlow Condensed,sans-serif;
 letter-spacing:.03em;cursor:pointer}
.filters button.on{background:var(--sodium);border-color:var(--sodium);color:#15202c;
 font-weight:600}
</style>""")
        p.append('<div class="filters">'
                 f'<button class="on" aria-pressed="true" onclick="filt(\'all\',this)">'
                 f'All {len(groups)}</button>'
                 f'<button aria-pressed="false" onclick="filt(\'mine\',this)">'
                 f'&#9733; Texas {n_mine}</button>')
        for lg in sorted({r.get("league") for r in rows if r.get("league")}):
            n = sum(1 for _, o in groups if o[0].get("league") == lg)
            p.append(f'<button aria-pressed="false" onclick="filt(\'lg:{lg}\',this)">'
                     f'{html.escape(lg)} {n}</button>')
        for b in allbooks[:8]:
            p.append(f'<button aria-pressed="false" onclick="filt(\'{b}\',this)">'
                     f'{html.escape(b)}</button>')
        p.append("</div>")
    else:
        p.append("""<style>.empty{border:1px solid var(--rule);border-radius:3px;
 padding:46px 22px;text-align:center;color:var(--slate);line-height:1.8;margin-top:22px}
 .empty b{color:var(--bone);display:block;margin-bottom:6px;
 font:600 19px Barlow Condensed,sans-serif}</style>
<div class="empty"><b>No mispriced bets right now</b>
That is the normal result most of the time.<br>Nothing here is a reason to lower the bar.</div>""")

    # ---- the bets
    p.append("""<style>
.bet{border-bottom:1px solid var(--rule);padding:19px 0 17px}
.bet:last-of-type{border-bottom:0}
.who{font:600 19px/1.2 Barlow Condensed,sans-serif;letter-spacing:.005em}
.what{color:var(--slate);font-size:14px;margin-top:1px}
.where{color:var(--dim);font-size:12px;margin-top:5px}
.lg{color:var(--sodium);font-weight:600;letter-spacing:.04em;margin-right:7px}
.track{position:relative;height:30px;margin:15px 0 0;border-bottom:1px solid var(--rule)}
.edgezone{position:absolute;left:0;top:9px;height:12px;
 background:linear-gradient(90deg,rgba(255,180,46,.16),rgba(255,180,46,.03));
 border-radius:1px}
.fairmark{position:absolute;top:2px;bottom:0;width:2px;background:var(--cold);
 transform:translateX(-1px)}
.fairmark::after{content:"";position:absolute;top:-3px;left:-3px;width:8px;height:8px;
 background:var(--cold);transform:rotate(45deg)}
.tick{position:absolute;top:11px;width:8px;height:8px;border-radius:50%;
 background:var(--slate);transform:translateX(-4px)}
.tick.best{width:13px;height:13px;top:8px;background:var(--sodium);
 transform:translateX(-6.5px);box-shadow:0 0 0 3px rgba(255,180,46,.18)}
.scale{display:flex;justify-content:space-between;color:var(--dim);font-size:11.5px;
 margin-top:5px}
.scale .fairlbl{color:var(--cold)}
.take{display:flex;align-items:baseline;gap:10px;margin-top:13px;flex-wrap:wrap}
.take .edge{font:700 27px/1 Barlow Condensed,sans-serif;color:var(--sodium)}
.take .price{font:600 18px/1 Barlow Condensed,sans-serif}
.take .book{color:var(--slate);font-size:13.5px}
.take .book b{color:var(--bone);font-weight:600}
.others{margin-top:11px;display:grid;grid-template-columns:1fr auto;gap:2px 14px;
 font-size:13px;color:var(--slate)}
.others .p{text-align:right;color:var(--bone)}
.others .hdr{grid-column:1/-1;color:var(--dim);font-size:11.5px;margin-bottom:3px}
.gap{margin-top:9px;font-size:12.5px;color:var(--sodium)}
</style>""")

    for (player, market, side, ln), offers in groups:
        top = offers[0]
        who, what = phrase(player, side, ln, market)
        star = "&#9733; " if top.get("mine") else ""
        mine = "1" if any(o.get("mine") for o in offers) else "0"
        books = "|" + "|".join(o["venue"] for o in offers) + "|"
        count = (f" &middot; {len(offers)} books pricing it" if len(offers) > 1
                 else " &middot; only book pricing it")

        p.append(f"""<div class="bet" data-mine="{mine}" data-books="{html.escape(books)}" data-lg="{html.escape(top.get('league','') or '')}">
  <div class="who">{html.escape(who)}</div>
  <div class="what">{html.escape(what)}</div>
  <div class="where"><span class="lg">{html.escape(top.get('league','') or '')}</span>
    {html.escape(top.get('matchup',''))}{count}</div>
  {ladder(offers, top['fair_p'])}
  <div class="take"><span class="edge num">+{top['ev']*100:.1f}%</span>
    <span class="price num">{html.escape(str(top['price']))}</span>
    <span class="book">at <b>{star}{html.escape(top['venue'])}</b></span></div>""")

        if len(offers) > 1:
            p.append('<div class="others"><div class="hdr">same bet, other books</div>')
            for o in offers[1:8]:
                s2 = "&#9733; " if o.get("mine") else ""
                p.append(f'<div>{s2}{html.escape(o["venue"])}</div>'
                         f'<div class="p num">{html.escape(str(o["price"]))} '
                         f'&middot; +{o["ev"]*100:.1f}%</div>')
            p.append("</div>")
            g = (top["ev"]-offers[-1]["ev"])*100
            if g >= 1:
                p.append(f'<div class="gap num">{g:.1f} points of edge between the best '
                         f'and worst price on this one bet</div>')
        p.append("</div>")

    # ---- the warnings, in the board's own voice
    p.append(f"""<style>
.rules{{margin-top:34px;border-top:2px solid var(--sodium);padding-top:16px;
 color:var(--slate);font-size:13px;line-height:1.65;max-width:62ch}}
.rules h2{{font:600 15px Barlow Condensed,sans-serif;color:var(--bone);
 letter-spacing:.04em;margin-bottom:9px}}
.rules p{{margin-bottom:11px}}
.rules b{{color:var(--bone);font-weight:600}}
.stamp{{color:var(--dim);font-size:11.5px;margin-top:18px}}
</style>
<div class="rules">
<h2>Before you tap anything</h2>
<p><b>An edge is not a lock.</b> A bet at +13% still loses more often than it wins when
the fair price is under half. You're being paid more than it's worth &mdash; that's all
it says about tonight.</p>
<p><b>Same stake every time.</b> ${unit:,.0f} on each. Betting more on the ones you like
best is how a real edge turns into a losing month.</p>
<p><b>Check the price before you take it.</b> These move and this page does not. If your
screen shows worse than the board, the edge has already gone.</p>
<p><b>Watch the depth on exchanges.</b> Novig and ProphetX are people betting each other.
A price can be real for $200 and gone after that. Type your stake in and see whether the
number holds before you confirm.</p>
<div class="stamp num">Built {now.strftime('%-d %b %Y, %-I:%M %p')} &middot;
fair prices from Pinnacle and Circa, two-sided devigged.</div>
</div>
<script>{JS}</script></body></html>""")
    return "\n".join(p)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
            formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--leagues",
        default="NFL,NBA,NHL,NCAAF,EPL,BUNDESLIGA,MLS,UFC,NCAAB")
    ap.add_argument("--out", default=str(Path.home() / "plays.html"))
    ap.add_argument("--min-ev", type=float, default=2.0)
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
    ap.add_argument("--from-raw")
    ap.add_argument("--sleep", type=float, default=1.2,
                    help="seconds between API calls")
    ap.add_argument("--key")
    args = ap.parse_args()

    E = load_edge()
    leagues = [l.strip().upper() for l in args.leagues.split(",") if l.strip()]

    payloads = []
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
                leagues = discover(key, sports)
                print(f"  {len(leagues)} leagues on this key: {','.join(leagues)}")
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
            time.sleep(args.sleep)
        if skipped:
            print(f"  no games today: {', '.join(skipped)}")

    seen = {}
    for lg, p in payloads:
        tgt = E.TX_VENUES if args.mine else ["all"]
        for r in E.find_edges(p, tgt, args.min_ev / 100.0,
                              args.max_ev / 100.0, args.max_stale,
                              None, True, 0.25, 0.75):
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
    out.write_text(render(rows, args.unit, ",".join(leagues)), encoding="utf-8")
    print(f"\nwrote {len(rows)} plays to {out}")
    print(f"open it with:  xdg-open {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
