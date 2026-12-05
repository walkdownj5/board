# board

A live +EV board for player props.

Fair prices come from **Pinnacle** (fallback Circa), two-sided devigged — the
sharpest number available, with the juice stripped out. A bet appears when a
book is paying more than that fair price says the outcome is worth.

- `edge.py` — pulls odds, devigs the reference, finds the mispricings
- `render.py` — turns them into the page
- `.github/workflows/scan.yml` — runs it every 2 hours and publishes to `docs/`

Leagues are discovered from the API, so the board follows whatever is in season
without anyone editing a list.

Not betting advice. An edge is not a prediction.
