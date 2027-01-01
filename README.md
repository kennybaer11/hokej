# NHL player points: line-change model

Step 1 of the line-change betting project: a data pipeline and a points projection model that responds
to lineup changes (line slot, linemates, PP1/PP2). Python 3, standard library only. Run it with `py`.

## Commands

```powershell
py -m nhlmodel update                       # download/process new completed games (last + current season)
py -m nhlmodel lines EDM --opp BUF --out edm.json   # lines EDM used last game -> editable lineup file
py -m nhlmodel project edm.json             # projections for that lineup
py -m nhlmodel backtest --start 2026-11-01  # walk-forward test of the model
```

Workflow when line rushes come out: run `lines` for the team, edit the JSON to match the reported
lines and PP units, then run `project`. Rows marked `<<` are players whose role change moves their
P(1+ point) by at least 5 percentage points versus their recent usage. Compare the `fair` odds column
with the book's price.

## Line-news watcher (step 2)

```powershell
py -m nhlmodel watch                 # game day: poll every 2 min until each game starts
py -m nhlmodel news EDM              # one-off: today's reported lines vs last game, projected
```

- Source: Daily Faceoff team line-combination pages, read as public HTML. robots.txt allows these
  pages and disallows only `/api/`. Each report carries the original source, usually a beat writer's
  tweet, plus a timestamp, the projected starting goalie and injuries.
- Each team's first report of the day is compared with the lines it **actually used in its last game**,
  which are what morning prop prices are usually built on. Later reports are compared with the
  previous report.
- A "change" means new linemates, a PP-unit change, or a player in or out of the lineup. Renumbering an
  unchanged line is ignored. Lines are ranked by their players' recent ice time, because
  sources number lines inconsistently.
- Alerts go to the console, `data/alerts.log` and a Windows notification. To get them on your
  phone too, set `HOKEJ_TELEGRAM_TOKEN` and `HOKEJ_TELEGRAM_CHAT` (your own Telegram bot).
- Snapshots are stored in `data/lines/<date>/<TEAM>.json`.
- Latency: Daily Faceoff usually posts a few minutes after the beat writer tweets. Reading X directly
  would be faster but needs a paid X API plan.

## Czech bookmaker prices

| Book | Market | How it gets in |
|---|---|---|
| Fortuna | "Hráč získá kanadský bod" (1+), "2 a více" (2+); all players; ~13% margin | **automatic**: headless browser, public pages, no login, 20 s between page loads (robots.txt) |
| Sazkabet (Allwyn) | "Kanadské body" tab: yes / no / 2+; all players; ~9% margin | **clipboard**: the site blocks automated browsers |
| Betano | "Body více než/méně než" O/U; ~15 top players; ~7.5% margin | **automatic**: Betano's own JSON feed (like the aces project), one request per game, 3 s apart; switches itself off for the day if Betano ever answers with a block or challenge |
| Chance | "Počet kanadských bodů hráče": yes / no / 2+ / 3+; all players; ~8.7% margin | **clipboard** (Chance blocks scripts); the webscraper.io extension is an option, as in bpoints |

```powershell
py -m nhlmodel edges --team EDM      # Fortuna (automatic) + Odds API if a key is present
py -m nhlmodel paste --watch         # optional: the same with the full table in a window
py -m nhlmodel paste                 # one-off: evaluate what is on the clipboard now
```

The background watcher (`watch --forever`) checks every market you copy on this PC, with nothing
to start: open the game on Sazkabet or Chance, press Ctrl+A, Ctrl+C, and any pick goes to Telegram.
`data/watch.log` gets one line per copy. Turn it off with `--no-clipboard`.

With `paste --watch` running, open the game on Sazkabet (**Kanadské body** tab) or Chance (the market
is on the game page), press Ctrl+A, Ctrl+C, and the table appears in that window, ending with a line
that names the PICKs. Other things you copy are ignored, and the same copy is evaluated once.
The bookmaker is detected from the text and the game from the player names (give a team, e.g.
`paste EDM`, to force it). Picks are not logged once the game has started. Every price read is saved to `data/odds/<date>/`.

Setup: `py -m pip install playwright` and `py -m playwright install chromium`, both already done on this PC.
The watcher reads Fortuna on line-change alerts and again about 10 minutes before faceoff (closing
price). Turn it off with `--no-fortuna`.

**PICK** = EV ≥ 3% **and** the player's role change points the same way (promotion → over,
demotion → under). Only picks go to `data/paper_bets.csv`. Big model-vs-market gaps without a role
change are usually model blind spots, such as a recent trade (e.g. Larkin DET→MTL) or injury news.
When the market's no-vig chance is known (Betano, Sazkabet), the role change must also explain at
least half of the model's gap to it. A small demotion on top of a big gap means the edge comes from
the model's general view of the player, not the line news. Example: Makar "no point" three times
on 15–17 Dec 2026, with a gap of 0.06 and a role change of 0.02; he scored 1, 3 and 3 points.

Per-team check (backtest Nov 2025–Apr 2026 + Nov–Dec 2026, actual lineups): every team gains from
line information. The best line weight per team (0.1–2.1 × the current) is noise: it does not
follow how often a team reshuffles its lines (correlation 0.2). Colorado sits in the middle and its
best weight is exactly the current one, so there is no team-specific discount.

## Running in the background

`py -m nhlmodel watch --forever` watches one NHL day after another. Days use US Eastern time, so
games at 01:00–04:00 CET still count as the same day. After the last faceoff of a day it settles
finished paper picks, then sleeps until 06:00 ET (12:00 CET). Output goes to `data/watch.log`.
Only one copy can run at a time; a second one exits right away. The Windows scheduled task
**Hokej NHL watcher** starts it 1 minute after each login. Remove it in Task Scheduler, or with
`Unregister-ScheduledTask -TaskName 'Hokej NHL watcher'`. To start it by hand, hidden:

```powershell
Start-Process "$env:LOCALAPPDATA\Python\pythoncore-3.14-64\pythonw.exe" -ArgumentList "-m","nhlmodel","watch","--forever" -WorkingDirectory "C:\Users\kenny\hokej" -WindowStyle Hidden
```

To stop it:

```powershell
Get-CimInstance Win32_Process -Filter "name='pythonw.exe'" | Where-Object { $_.CommandLine -like '*nhlmodel*' } | ForEach-Object { Stop-Process -Id $_.ProcessId }
```

### Backup on the server

When the laptop sleeps or is off, betken.cz's server takes over (`nhlmodel/backup.py`, started by cron every
five minutes through `posession/deploy/run_hokej.sh`). The laptop's watcher records every 4 minutes that it
works; after 15 minutes of silence the server watches the line news and Fortuna itself, and hands back when the
laptop returns. Both share lines, prices and tips through the database (`nhlmodel/sync.py`), and a tip is logged
only by the machine that claimed it first, so nothing is tipped twice.

- Betano refuses the server and SazkaBet / Chance are read on request, so the server has Fortuna only. A tip over
  12% needs a second bookmaker: a price the laptop saved in the last 12 hours, or it is not logged.
- If Fortuna refuses the server, its reader stays off for the day. It never tries to get past a block.
- First set-up: `py -m nhlmodel share-base` sends the processed games (3 MB) to the database once.
- The server's last log lines are in the database: `hockey.sync`, path `log/backup`.
- The live box of `/hockey/pulls` can run on the server all the time (`nhlmodel/liveserver.py`, `live-server`, cron through
  `posession/deploy/run_hokej_live.sh`). The laptop then reads only the leagues the server can't, and takes over
  after 3 minutes of silence (`hockey.pull_live_host`). Which sources the server can read: `hockey.sync`, path `log/live`.
- The server clones this repo without a key, so it must stay public (or get a deploy key).

## Telegram and betken.cz

Telegram messages use the same bot and chat as the football, tennis and CS2 tips, with 🏒 in front.
Only new paper picks are sent (from the watcher and from `paste`), one short block each: player,
bet, price and book, **stake** (Vklad N/10, tenths of a unit), EV, game, and **min**, the lowest price that still has 3% value (if the price
has dropped, bet only at or above it). When a newer lineup takes away the reason for a logged tip before the game (the
player is out, or his role is back to about his usual one), one more message says the tip no longer holds (❌); it is
sent once, noted in `data/paper_cancelled.csv`, and the tip still counts in the results. Line changes without a pick go to `data/alerts.log` only.

The book name links to the match page (Fortuna and Betano: saved in `data/odds/links.json` when
they are read; the link is used for 36 hours) or else to the book's NHL page (Sazkabet, Chance).
betken.cz shows the same link next to each pick (column `url` in `hockey.tip`, fixed at faceoff).

The watcher asks Windows not to sleep while it runs (also on battery). Closing the lid still
sleeps unless the lid action is "Do nothing".

Shutting the PC down at night is fine. Through the evening the watcher re-reads Fortuna and Betano
every 45 minutes for games with open picks. If the PC is off at faceoff, the last of those reads
(taken at most 6 h before faceoff) stands in as the closing price. `close_min_before` in
`paper_results.csv` records how early it was, and the report lists these early closes separately.
After the next logon the scheduled task starts the watcher again (within a minute). It settles
last night's picks once their games have finished, without re-reporting picks settled before.

Stake uses the same rule as the other sports on betken.cz: quarter Kelly, with 0 to 25% of the bankroll
mapped onto 0 to 10, capped by how many hockey picks have settled (fewer than 10: 1/10; 25: 2;
50: 3; 100: 5; 200: 7; then 10). So every pick is 1/10 until the record says otherwise.
`py -m nhlmodel telegram-test` sends a test message.

Paper picks are mirrored into the betken.cz database (`hockey.tip`) and shown at
https://betken.cz/hockey (Tips / Results). The page code is in the posession repository
(`app.py` `_hockey_page`, `templates/hockey.html`). Publishing happens automatically after a
pick is logged, after `paste` and after the daily settlement. `py -m nhlmodel publish` does it by hand.

Both read `DATABASE_URL`, `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` from environment variables or
from `C:\Users\kenny\posession\scraper\.env` (`nhlmodel/config.py`). This repository holds no secrets.

## Goalie pulls at three down (Europe, NHL, AHL)

Which teams empty the net when they trail by three, when, on a power play or not, and who scores next.
The Spengler Cup (`sp`, spenglercup.ch) is only in the fixtures and the live box: it does not report goalies, its teams keep
the figures of their own league.

Separate from the points model. Leagues: Liiga, Mestis, DEL, DEL2, National League, ICE Hockey League (Austria), SHL,
HockeyAllsvenskan (Sweden's second league, no play-offs), Metal Ligaen, Extraliga, UK Elite League (no Challenge
Cup, no two-game quarter-finals), Ligue Magnus (France), NHL (from the files in `data/raw`, no
download of its own), AHL (official game reports, times worked out as for DEL2). NHL and AHL: regular season only. Only this season counts, until the end of October last season as well. The Alps
Hockey League is not covered: its data service only accepts the league's own site.

```powershell
py -m nhlmodel pulls                         # read the new games, print the table per league
py -m nhlmodel pulls --publish               # the same, and replace the tables behind betken.cz/hockey/pulls
py -m nhlmodel pulls --no-fetch --reparse    # work everything out again from the saved reports
py -m nhlmodel pulls --live --publish        # keep reading the games being played now (the watcher does this itself)
```

The server does the `--publish` run every morning at 7:45 (`nhlmodel/pullserver.py`, `pulls-server`, cron through
`posession/deploy/run_hokej_pulls.sh`), again at 8:45 and 9:45 for leagues that failed. When something is still missing at
10:00 the watcher on the laptop does it. Both share the parsed games through `hockey.pull_share`, so after a change of the
readers run `pulls --reparse --publish` on the laptop once. The server's last output: `hockey.sync`, path `log/pulls`. What
counts as a situation and how the chance for the next game is worked out is described at the top of `nhlmodel/pulls.py`.

- `pulllive.py` reads the same sources while a game is on, for the "playing now" box (`hockey.pull_live`, one row).
  Not DEL2: its site refused both machines on 30 Dec 2026, so it is read once a day, slowly, for the statistics only.
- `pullsaved.py`: while del-2.org refuses the program, DEL2 games are added by hand. Save a finished game's "Spielbericht" and
  "Spielerstats" in the browser (Ctrl+S, into Downloads), then `py -m nhlmodel pulls-add --publish`. It asks the site for nothing. Save every
  game in which a team was three down in the third period, also those without a pull, or the rates come out too high.
- `pullsk.py`: Slovakia, proven pulls only (`pulls --league sk`; also part of the full run). Its source has no goalie
  times, only the goals charged to each goalie, so a pull is seen only when it ended with a goal into the empty net. A
  separate table (`hockey.pull_proven`), never part of the rates or chances.
- `pullfeeds.py` reads the official game reports (`data/pulls/`). Czechia publishes only each goalie's minutes, so
  the time is worked out from them, the goals, the penalties and the commentary; `approx` marks an estimate.
  DEL2 gives the same minutes plus the empty-net goals (`spells`, tested on eight leagues with known times: 96 % of the
  pulls found, 4 % false); live its goalie minutes stop when he leaves, so pulls are seen to the second.
  The AHL works the same way, but its report moves only with an event, so live a pull shows about two minutes late.
  The Danish report leaves out roughly one pull in six.
- **Each autumn** add the new SHL and HockeyAllsvenskan schedule ids to `SWE` in `pullfeeds.py` (the number in the
  stats.swehockey.se schedule address, SHL play-offs in spring too), else those leagues get no new games.
- `pullgames.py` reads the fixtures of the next ten days for the page's "Today" list (Prague time).
- `pullcoach.py` has the coaches. Finland and the DEL do not name them in the report: past changes are typed in
  (`SEED`), new ones are looked up on Wikipedia and penny-del.org. The other leagues name the coach per game.

## Paper trading (step 4)

The NHL sometimes changes who scored or assisted after a game (3 of 625 games by 29 Dec 2026). Goals and assists of the
last three days are therefore read again at each new day (`ingest.reread`), and a settled pick follows. Every pick changed
this way is in the watcher's log and, with its old result, in `data/tip_corrections.csv`; the bookmaker may have settled it
on the first version. `py -m nhlmodel update --recheck` checks every game of the last two seasons once.

Run it for 4–6 weeks before betting real money. Daily routine:

1. **Evening (before ~01:00):** start the watcher and leave it running through the last faceoff.
   ```powershell
   py -m nhlmodel watch
   ```
   On a line change it reads Fortuna and Betano, logs PICKs to `data/paper_bets.csv` and sends them to Telegram.
   About 10 minutes before each faceoff it saves Fortuna's closing prices.
2. **On an alert:** open Sazkabet (and Betano if the player is listed), copy the points market, then run
   leave `py -m nhlmodel paste --watch` open and just Ctrl+A, Ctrl+C. That logs Sazkabet/Chance PICKs too.
3. **Closing price for Sazkabet/Chance picks:** copy the same market again shortly
   before faceoff. Without that, those picks get a result but no CLV.
4. **Next day:**
   ```powershell
   py -m nhlmodel results
   ```
   It downloads finished games, settles every pick (overtime counts, shootout doesn't, a player who
   didn't play = void), and writes `data/paper_results.csv`.

What the report means:
- **CLV** = your price ÷ closing price − 1, at the same book. The closing price is the last snapshot
  after the pick and before faceoff. This is the main verdict: after 50–100 picks, an average CLV
  clearly above 0 with most picks beating the close means the line-change edge is real.
- **EV at no-vig close** (only where the book quotes both sides, e.g. Sazkabet yes/no, Betano O/U): your
  price against the margin-free closing probability. This is the best estimate of your true edge.
- **ROI** with a 95% range. With prices around 2–5 it takes hundreds of picks before ROI says
  much, so judge by CLV first.

## Bookmaker odds via The Odds API (optional, US books)

Needs a key from [The Odds API](https://the-odds-api.com). Save it in `odds_api_key.txt` in this
folder, or set the `HOKEJ_ODDS_API_KEY` environment variable.

```powershell
py -m nhlmodel edges                 # price-check every game today (1 credit per game)
py -m nhlmodel edges --team EDM      # one game only
py -m nhlmodel watch --min-ev 0.03   # watcher + odds on line changes + closing snapshots
```

- Market: `player_points` (over/under 0.5, 1.5, ...). The model's P(over) comes from its Poisson mean.
- `mkt` is the books' own no-vig probability (median across books quoting both sides). When the
  model and the market disagree a lot, the model is often wrong, e.g. on injury news it doesn't know.
- Credits are used only by the watcher: once per line-change alert (for that game) and once per
  game about 10 minutes before faceoff (the closing price, for CLV). With 10 games a day, expect
  around 20–40 credits.
- Every response is saved to `data/odds/<date>/`. Picks at or above `--min-ev` go to
  `data/paper_bets.csv` (once per game/player/side/line) for the step 4 paper trading.
- Coverage: per the API docs, NHL player props come mostly from **US bookmakers**.

## Lineup file

```json
{
  "team": "EDM", "opp": "BUF",
  "forwards": [["Connor McDavid", "Zach Hyman", "Ryan Nugent-Hopkins"], ["...", "...", "..."]],
  "defense":  [["Mattias Ekholm", "Evan Bouchard"], ["...", "..."]],
  "pp1": ["Connor McDavid", "Leon Draisaitl", "..."],
  "pp2": ["..."]
}
```
Names can be full names, unique last names (within the team), or NHL player IDs. Accents are optional.

## Model

Expected points = λ_EV + λ_PP + λ_other, then P(1+) = 1 − e^(−λ) (Poisson).

- **λ_EV** = 5v5 TOI for the line slot × line's on-ice GF/60 (mean of linemates) × player's share of on-ice goals he gets a point on (IPP) × opponent 5v5 GA factor
- **λ_PP** = PP TOI for PP1/PP2 × unit's on-ice PP GF/60 × PP IPP × opponent PK factor
- **λ_other**: OT, 4v4, empty-net and shorthanded points
- **Opponent goalie**: λ_EV and λ_PP × (tonight's starter's goals per shot ÷ his team's usual goals per
  shot), both shrunk toward the league with 1,500 pseudo-shots. The starter comes from the line news
  (Daily Faceoff "g1"). The team's usual goalies are already in its defence rating, so only the
  difference counts. Data: `nhlmodel/goalies.py`, cached in `data/goalies.json`.
- **Home ice and back-to-backs**: × 1.018 at home, × 0.982 away; × 0.936 on the second night of a
  back-to-back, × 1.012 otherwise (keeps the average level). The opponent being on a back-to-back
  showed no effect beyond its backup goalie, which the goalie factor already covers.
- **Market team goals**: Betano's team totals (over/under 1.5/2.5/3.5 goals per team) give the market's
  expected goals for each team. Divided by the model's own expected team goals and by the average of
  that ratio over the logged games, it scales the team's players by that factor^`TG_WEIGHT` (0.5,
  capped 0.8–1.25 before the power). This brings in things the model doesn't see: injuries, form,
  back-to-backs, home ice. It moves teams relative to each other, not the overall level.
  Logged to `data/team_goals.csv`; the scan header shows both factors per team.

Every rate is shrunk toward the league average for the position and recency-weighted (half-life 120
days for rates, 21 days for TOI). Slot TOI shares (L1–L4, D1–D3, PP1/PP2) are league averages measured
from the data. Shrinkage constants are at the top of `nhlmodel/model.py`.

## Data

- Play-by-play: `api-web.nhle.com/v1/gamecenter/{id}/play-by-play`
- Shifts: `api.nhle.com/stats/rest/en/shiftcharts`; when that is empty, the HTML TOI reports on nhl.com.
  Right after a game the list is often cut short, so before each new day (and on `update`) the shifts of the last
  games are read again 6+ hours after their start and the games processed anew; the fullest list is kept
- Raw responses are cached in `data/raw/`, and processed games are stored in `data/processed/{game_id}.json`

Processing has been checked against the official boxscore: points and TOI match exactly.

## Backtest (walk-forward, P(1+ point))

Holdout: 2026-01-05 to 2026-03-31, last season. The parameters were tuned on Nov–Dec 2026, so this period is out of sample.

| | log loss, all (n=18,446) | log loss, line-change spots (n=964) |
|---|---|---|
| naive (pts/game) | 0.6182 | 0.6690 |
| model, own recent role | 0.5971 | 0.6475 |
| model + lineup | **0.5960** | **0.6366** |

Line-change spots:

| | base | with lineup | actual |
|---|---|---|---|
| promoted | 0.329 | 0.397 | **0.394** |
| demoted | 0.454 | 0.390 | **0.368** |

The raw lineup effect overshoots by about 2×, so `LINE_WEIGHT = 0.5` trusts half of it.
From 26 Dec 2026 only a quarter of the ice time a player loses by moving down is trusted (`TOI_DOWN = 0.25`): on the
lines as reported before 46 games, players moved down kept scoring as usual.

From 31 Dec 2026 the share depends on the new role (`model.line_weight`): 50% for first line + first power play, 20% for
every other change, up or down. Test: each team's lines from its previous game taken as tonight's (186 game days, 47,588
player-games). For players moved up, the share of the change that showed in points was 51% on first line + first power
play, 32% first line only, 21% second line + first power play, 10% second line, 13% third line, 5% defence on the first
power play, none for other defencemen; 22% overall. Replayed on 95 games with real two-way prices, 1+ bets with a 5%
edge fell from 146 (promised +17.8u, made -3.6u) to 47 (+5.9u, -2.7u): the edge is more honest, a profit is not proven.
The old weights are kept only to measure the size of a role change (`edges.role_change`).

Memory: scoring rates weight past games by a mix of a 120-day half-life (70%) and a 480-day one
(30%). With 120 days alone the model overreacted to early-season form. In Nov–Dec 2026, players
running hot got 35.4% against 31.1% actual, and cold ones 48.7% against 52.2%. The mix halves that
error with no loss in overall accuracy. Bookmakers price form toward the long-term level too.

Opponent goalie (actual starter; 1,500 pseudo-shots), log loss, all players:

| | Jan–Mar 2026 (n=18,446) | Nov–Dec 2026 (n=10,688) |
|---|---|---|
| no goalie factor | 0.59441 | 0.59618 |
| goalie factor | **0.59406** | **0.59615** |

Home ice and back-to-backs (fitted on 2025-26, tested on Nov–Dec 2026), log loss:

| | Jan–Mar 2026 (in fit) | Nov–Dec 2026 (test) | Nov–Dec 2026, teams on a back-to-back (n=1,523) |
|---|---|---|---|
| without | 0.59406 | 0.59615 | 0.55585 |
| with | **0.59401** | **0.59559** | **0.55304** |

Goalie factor: a small gain, as expected: a goalie's save rate is mostly noise over a few hundred shots, so it is shrunk hard.

Market team goals: there are no historical team-total prices to backtest with, so `TG_WEIGHT = 0.5`
is a cautious start. Every price the watcher reads is logged. After a few weeks,
`py -m nhlmodel teamgoals` compares model-only, market-only and blends against the goals actually
scored and names the best weight.

Model vs market: picks alone are far too few to judge the model, so every player a book quotes
both ways (Betano over/under, Sazkabet yes/no when copied) is logged to `data/model_market.csv`
with the model's chance next to the no-vig market chance, also at the closing read.
`py -m nhlmodel compare` scores them on finished games: market vs model vs blends (how much of
the model's disagreement is worth keeping), the line weight replayed from 0 to 1 (should line
changes count more or less than 0.5?), the role-changed players, and the rows where the model
disagrees by 5+ points. Read it after a week or two (a few hundred rows).

Calibration: the raw model was too compressed. Depth players were about 3 points too high and stars too low.
It is corrected with λ_cal = 1.12 · λ^1.2, fitted on Jan–Mar 2026 and checked on Nov–Dec 2026. On
the check period every probability bucket is within 1–2 points, and the 2+ points rate matches
(9.4% predicted vs 9.5% actual).
Caveat: the backtest takes lines from the shift data of the same game, which approximates knowing the
line rushes before the game but isn't identical to it.

## Not in the model yet

- Team-specific slot TOI
- Live odds (step 3) and the line-news feed (step 2)
