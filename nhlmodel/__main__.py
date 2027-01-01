"""CLI:  py -m nhlmodel {update,lines,project,backtest} ..."""
import argparse
import json
import sys
from pathlib import Path

from . import backtest, ingest
from .model import Model, lineup_from_game
from .report import table
from . import books, edges, settle
from .watch import Watcher, clip_watch, paste, scan


def cmd_update(a):
    cur = ingest.current_season()
    prev = f"{int(cur[:4]) - 1}{cur[:4]}"
    for x in ingest.update(a.seasons or [prev, cur], workers=a.workers, everything=a.recheck):
        print("  " + x)


def cmd_lines(a):
    games = [g for g in ingest.load_games() if a.team in (g["home"], g["away"])]
    if not games:
        sys.exit(f"no games for {a.team}")
    g = games[-1]
    lu = lineup_from_game(g, a.team)
    lu["_from_game"] = f'{g["date"]} {g["away"]}@{g["home"]} ({g["game_id"]})'
    if a.opp:
        lu["opp"] = a.opp
    text = json.dumps(lu, indent=2, ensure_ascii=False)
    if a.out:
        Path(a.out).write_text(text, encoding="utf-8")
        print(f"wrote {a.out} (lines from {lu['_from_game']}) - edit it, then run: py -m nhlmodel project {a.out}")
    else:
        print(text)


def cmd_project(a):
    lu = json.loads(Path(a.lineup).read_text(encoding="utf-8"))
    m = Model(ingest.load_games())
    print(f'{lu["team"]} vs {lu["opp"]}   (model fit through {m.ref})')
    print(table(m.project_lineup(lu)))
    print(LEGEND)


LEGEND = ("\nbase = projection from the player's own recent role; diff = effect of this lineup."
          "\nfair = no-vig American odds for 1+ point.  << marks role changes worth checking against the book.")


def cmd_news(a):
    w = Watcher(update=not a.no_update, fortuna=False, betano=False)
    team = a.team.upper()
    if team not in w.teams:
        sys.exit(f"{team} has no game on {w.day}")
    print(w.check(team, force=True, manual=True))
    print(LEGEND)


EDGE_LEGEND = ("\nbet: over 0.5 = 1+ point, under 0.5 = no point, over 1.5 = 2+ points."
               "\nmodel = model P(bet wins); mkt = book's no-vig P (only where both sides are quoted);"
               "\nbest = best decimal price and its book; EV = model x price - 1; PICK = EV >= 5% at the pre-news market price and backed by a role change (morning pastes only set that price, they never log picks; over 12% a second bookmaker must show >= 5% too);"
               "\nrole = P(1+) change from today's lines vs the player's recent role.")


def cmd_watch(a):
    if a.forever:
        from .watch import file_logger, forever
        forever(interval=a.interval, min_ev=a.min_ev, fortuna=not a.no_fortuna, betano=not a.no_betano,
                log=file_logger(), clipboard=not a.no_clipboard)
        return
    w = Watcher(day=a.day, threshold=a.threshold, update=not a.no_update, min_ev=a.min_ev, regions=a.regions,
                fortuna=not a.no_fortuna, betano=not a.no_betano)
    try:
        w.run(interval=a.interval, once=a.once)
    finally:
        w.close()


def cmd_edges(a):
    w = Watcher(update=not a.no_update, regions=a.regions, fortuna=not a.no_fortuna, betano=not a.no_betano)
    try:
        scan(w, min_ev=a.min_ev, limit=a.limit, teams=[t.upper() for t in a.team] if a.team else None)
    finally:
        w.close()
    print(EDGE_LEGEND)


def cmd_paste(a):
    if a.watch:
        print(EDGE_LEGEND)
        try:
            clip_watch(min_ev=a.min_ev, log_picks=not a.no_log)
        except KeyboardInterrupt:
            print("stopped")
        return
    text = Path(a.file).read_text(encoding="utf-8") if a.file else books.clipboard_text()
    from . import sync
    if sync.enable():
        sync.catch_up()
    w = Watcher(update=False, fortuna=False, betano=False)
    print(paste(w, a.team.upper() if a.team else None, text, min_ev=a.min_ev, log_picks=not a.no_log))
    sync.share()
    print(EDGE_LEGEND)


def cmd_results(a):
    if not a.no_update:
        ingest.update([ingest.current_season()], log=lambda *x: None)
    rows = settle.settle(print)
    settle.report(rows)
    if rows:
        print(f"\nDetails: {settle.RESULTS}")
        from . import publish
        publish.safe_push()


def cmd_toi(args):
    from . import toicheck
    if args.backfill:
        toicheck.backfill()
    toicheck.report()


def cmd_backup(a):
    from . import backup
    backup.main(log=lambda m="": print(m, flush=True))


def cmd_live_server(a):
    from . import liveserver
    say = lambda m="": print(m, flush=True)
    liveserver.check(say) if a.check else liveserver.main(say)


def cmd_share_base(a):
    from . import sync
    sync.send_base()


def cmd_publish(a):
    from . import publish
    publish.push()


def cmd_telegram_test(a):
    from .report import telegram
    ok = telegram("🏒 <b>Hockey alerts are connected.</b>\nLine changes with a role move and paper picks "
                  "will arrive here.")
    print("Telegram message sent." if ok else "Telegram message NOT sent - see above.")


def cmd_backtest(a):
    games = ingest.load_games()
    recs = backtest.run(games, a.start, a.end or "9999-12-31")
    backtest.report(recs)


def cmd_compare(a):
    from . import compare
    compare.report()


def cmd_teamgoals(a):
    from . import teamgoals
    teamgoals.report()


def cmd_pulls_server(a):
    from . import pullserver
    pullserver.main()


def cmd_pulls_add(a):
    from . import pullsaved
    pullsaved.main(a.folder, a.publish)


def cmd_pulls(a):
    if a.live:
        from . import pulllive
        return pulllive.run(publish=a.publish, leagues=a.league)
    from . import pulls
    if a.league and "sk" in a.league and len(a.league) > 1:
        raise SystemExit("sk (proven pulls only) runs on its own: --league sk")
    pulls.run(a.league, fetch=not a.no_fetch, publish=a.publish, reparse=a.reparse)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="nhlmodel")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("update", help="download + process completed games")
    p.add_argument("--seasons", nargs="*", help="e.g. 20252026 20262027 (default: previous + current)")
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--recheck", action="store_true", help="read the goals and assists of every game again (NHL corrections)")
    p.set_defaults(f=cmd_update)
    p = sub.add_parser("lines", help="lines a team used in its last game, as an editable lineup JSON")
    p.add_argument("team")
    p.add_argument("--opp")
    p.add_argument("--out")
    p.set_defaults(f=cmd_lines)
    p = sub.add_parser("project", help="project points for a lineup JSON")
    p.add_argument("lineup")
    p.set_defaults(f=cmd_project)
    p = sub.add_parser("news", help="today's reported lines for one team vs its last game, projected")
    p.add_argument("team")
    p.add_argument("--no-update", action="store_true")
    p.set_defaults(f=cmd_news)
    p = sub.add_parser("watch", help="poll reported lines for today's games and alert on changes")
    p.add_argument("--interval", type=int, default=120, help="seconds between polling rounds")
    p.add_argument("--threshold", type=float, default=0.05, help="flag P(1+) moves at least this big")
    p.add_argument("--day", help="YYYY-MM-DD NHL date (default: today in US Eastern time)")
    p.add_argument("--once", action="store_true", help="one polling round, then exit")
    p.add_argument("--no-update", action="store_true", help="skip downloading new games first")
    p.add_argument("--min-ev", type=float, default=edges.MIN_EV, help="log/alert picks with at least this EV")
    p.add_argument("--regions", default="us", help="Odds API regions, e.g. us or us,eu (cost x regions)")
    p.add_argument("--no-fortuna", action="store_true", help="don't read Fortuna prices")
    p.add_argument("--no-betano", action="store_true", help="don't read Betano prices")
    p.add_argument("--no-clipboard", action="store_true", help="with --forever: don't check copied markets")
    p.add_argument("--forever", action="store_true",
                   help="keep watching day after day (log in data/watch.log); used by the Windows auto-start")
    p.set_defaults(f=cmd_watch)
    p = sub.add_parser("backup", help="on the server (cron): watch while the laptop is silent")
    p.set_defaults(f=cmd_backup)
    p = sub.add_parser("live-server", help="on the server (cron): read the games being played now for betken.cz")
    p.add_argument("--check", action="store_true", help="only try every source once and print the outcome")
    p.set_defaults(f=cmd_live_server)
    p = sub.add_parser("pulls-server", help="on the server (cron): the daily update of the goalie-pull statistics")
    p.set_defaults(f=cmd_pulls_server)
    p = sub.add_parser("share-base", help="send the processed games to the server's backup (first set-up)")
    p.set_defaults(f=cmd_share_base)
    p = sub.add_parser("edges", help="price-check today's games: model vs bookmaker player-points prices")
    p.add_argument("--team", nargs="*", help="only games of these teams")
    p.add_argument("--min-ev", type=float, default=0.0)
    p.add_argument("--limit", type=int, default=15)
    p.add_argument("--regions", default="us")
    p.add_argument("--no-fortuna", action="store_true")
    p.add_argument("--no-betano", action="store_true")
    p.add_argument("--no-update", action="store_true")
    p.set_defaults(f=cmd_edges)
    p = sub.add_parser("paste", help="evaluate a points market copied from Chance / Sazkabet / Betano / Fortuna")
    p.add_argument("team", nargs="?", help="either team of the game, e.g. EDM (default: found from the players)")
    p.add_argument("--watch", action="store_true", help="keep running and evaluate every market you copy")
    p.add_argument("--file", help="read the copied text from a file instead of the clipboard")
    p.add_argument("--min-ev", type=float, default=edges.MIN_EV)
    p.add_argument("--no-log", action="store_true", help="don't log picks to paper_bets.csv")
    p.set_defaults(f=cmd_paste)
    p = sub.add_parser("compare", help="model vs market on every priced player (finished games)")
    p.set_defaults(f=cmd_compare)
    p = sub.add_parser("teamgoals", help="test the market team-goals factor on logged games")
    p.set_defaults(f=cmd_teamgoals)
    p = sub.add_parser("results", help="settle paper picks and report ROI and closing line value")
    p.add_argument("--no-update", action="store_true", help="skip downloading finished games first")
    p.set_defaults(f=cmd_results)
    p = sub.add_parser("toi", help="ice time: what the reported lines said vs what players played")
    p.add_argument("--backfill", action="store_true", help="first rebuild rows from saved lines of past days")
    p.set_defaults(f=cmd_toi)
    p = sub.add_parser("publish", help="copy paper picks to betken.cz's database (hockey.tip)")
    p.set_defaults(f=cmd_publish)
    p = sub.add_parser("telegram-test", help="send one test message to the Telegram chat")
    p.set_defaults(f=cmd_telegram_test)
    p = sub.add_parser("pulls", help="European leagues, NHL and AHL: who pulls the goalie when trailing by three")
    p.add_argument("--league", action="append", choices=["fi", "me", "de", "d2", "ch", "at", "se", "sa", "dk", "cz", "uk", "fr", "nh", "ah", "sp", "sk"],
                   help="only this league (repeatable; default: all)")
    p.add_argument("--no-fetch", action="store_true", help="only the reports already on disk")
    p.add_argument("--reparse", action="store_true", help="read the saved reports again (after a change of the readers)")
    p.add_argument("--publish", action="store_true", help="also copy the result to betken.cz's database")
    p.add_argument("--live", action="store_true", help="keep reading the games being played now (Ctrl+C ends it)")
    p.set_defaults(f=cmd_pulls)
    p = sub.add_parser("pulls-add", help="DEL2 games from pages saved in the browser (Spielbericht + Spielerstats)")
    p.add_argument("folder", nargs="?", help="where the saved pages are (default: Downloads)")
    p.add_argument("--publish", action="store_true", help="also update betken.cz")
    p.set_defaults(f=cmd_pulls_add)
    p = sub.add_parser("backtest", help="walk-forward backtest")
    p.add_argument("--start", required=True)
    p.add_argument("--end")
    p.set_defaults(f=cmd_backtest)
    a = ap.parse_args(argv)
    a.f(a)


if __name__ == "__main__":
    main()
