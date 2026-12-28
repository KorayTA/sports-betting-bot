import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import context, db, grade, nfl, odds, paper, pricing, ticket
from .settings import DATA, BetbotError, api_key, config, read_json, write_json

DRAFT = DATA / "draft.json"
STALE_HOURS = 6


def words(text):
    return [w.strip() for w in text.split(",") if w.strip()]


def pct(x):
    return "  - " if x is None else f"{x * 100:.0f}%"


def load():
    snap = odds.latest()
    ctx = context.load()
    if any(e["id"] not in ctx["games"] for e in snap["events"]):
        raise BetbotError("The game info doesn't match the odds on file. Run refresh again.")
    age = odds.age_hours(snap)
    if age > STALE_HOURS:
        print(f"WARNING: these odds are {age:.0f} hours old. Refresh before betting.\n")
    # Drop games that have kicked off since the last pull.
    live = {e["id"] for e in odds.pick_events(snap["events"])}
    snap["events"] = [e for e in snap["events"] if e["id"] in live]
    if not snap["events"]:
        raise BetbotError("Every game in the last pull has started. Refresh for the next slate.")
    return snap, ctx, pricing.candidates(snap, ctx, config())


def show_leg(x):
    print(f"{x['id']}  {x['pick']}  ({x['sport'].upper()}: {x['game']}, {x['kickoff_et']})")
    tail = ""
    if x["model_hit"] is not None:
        tail = f"  model {pct(x['model_hit'])}, projects {x['projection']}"
        if abs(x["model_hit"] - x["hit"]) > 0.15:
            tail += " (far from the market: find out why)"
    print(f"        {x['american']}  hit {pct(x['hit'])} ({x['method']}, {x['books']} books){tail}")
    if x["last5"]:
        print(f"        last 5: {', '.join(f'{v:g}' for v in x['last5'])}")
    stop = f"skip if worse than {x['worst_price']}"
    if x["worst_line"] is not None:
        stop += f" or the line is worse than {x['worst_line']:+g}" if x["market"] == "spreads" \
            else f" or the line is worse than {x['worst_line']:g}"
    print(f"        {stop}" + (f"  FLAGS: {'; '.join(x['flags'])}" if x["flags"] else ""))


def show_summary(s):
    print(f"\n{s['legs']} legs, ${s['stake']:g} pays about ${s['payout']:,.2f} ({s['american']})")
    print(f"Hits about 1 in {s['one_in']:g} ({s['hit'] * 100:.1f}%). Average cost of this bet: ${s['avg_loss']:.2f}")
    for w in s["windows"]:
        n = w["legs"]
        print(f"  {w['kickoff_et']}: {n} leg{'s' * (n > 1)}, still alive afterwards about 1 in {1 / w['alive_after']:.0f}")
    if s["same_game"]:
        print("  Two legs share a game, so they can win or lose together. Hard Rock may price that differently.")


def c_status(a):
    cfg = config()
    try:
        api_key()
        print("Odds key: set")
    except BetbotError as e:
        print(f"Odds key: MISSING. {e}")
    if odds.SNAPSHOT.exists():
        s = odds.latest()
        names = sorted({e["sport"] for e in s["events"]})
        print(f"Odds: {len(s['events'])} games ({', '.join(names)}), {odds.age_hours(s):.1f} hours old, credits left {s['credits_left']}")
    else:
        print("Odds: none yet")
    print(f"Bet this month: ${db.spent_this_month():g} of ${cfg['monthly_cap']:g} cap")
    print(f"Tickets logged: {len(db.tickets(100000))} real, {len(db.tickets(100000, paper=True))} paper. "
          f"Results still to look up: {len(grade.pending())}")
    print(f"Paper credits used today: {paper.spent_today()} of {cfg['paper']['daily_credits']}")


def c_check(a):
    live = odds.check()
    print("Connected. The key works, and this check used no credits.")
    print(f"In season now: {', '.join(live) or 'none of the sports in config.json'}")


def c_sports(a):
    """What's on. Free: listing games costs no credits."""
    for name in a.sports or config()["sports"]:
        try:
            found = odds.upcoming(name, a.days, a.games)
        except odds.Refused:
            found = []
        if not found:
            continue
        print(f"{name}: {len(found)} games, full pull up to {odds.cost_of(found, False)} credits, "
              f"quick pull {odds.cost_of(found, True)}")
        for e in found[:None if a.sports else 4]:
            when = odds.kickoff(e).astimezone(odds.ET).strftime("%a %I:%M %p")
            print(f"  {when}  {e['away_team']} vs {e['home_team']}")
        if not a.sports and len(found) > 4:
            print(f"  ... {len(found) - 4} more")


def c_refresh(a):
    if a.paper:
        raise BetbotError("Paper odds are pulled by `betbot paper`, which keeps to the credit budget.")
    chosen, cost, empty = odds.plan(a.sports or config()["default_sports"], a.days, a.quick, a.games)
    print(f"{len(chosen)} games. This uses up to {cost} odds credits.")
    if empty:
        print(f"Nothing on for: {', '.join(empty)}")
    if a.plan:
        for e in chosen:
            print(f"  {e['sport']}: {e['away_team']} vs {e['home_team']}")
        return
    cap = config()["max_credits_per_refresh"]
    if cost > cap and not a.yes:
        raise BetbotError(f"That is over the {cap}-credit limit in config.json. Narrow it with "
                           "--games or --days, use --quick, or add --yes.")
    snap = odds.refresh(chosen, a.quick)
    ctx = context.build(snap["events"])
    print(f"Done. Credits left: {snap['credits_left']}.")
    if ctx["stats_through"]:
        print(f"NFL stats through {ctx['stats_through']}. Injury report: {ctx['injury_report']}.")
    if any(e["sport"] != "nfl" for e in snap["events"]):
        print("Stats, injuries and weather are only built in for the NFL. Research them for the other games.")
    for f in snap["failed"]:
        print(f"  Problem: {f}")


def c_slate(a):
    snap, ctx, legs = load()
    if ctx["week"]:
        print(f"NFL {ctx['season']} week {ctx['week']}. Injury report: {ctx['injury_report']}.")
    for e in snap["events"]:
        g = ctx["games"][e["id"]]
        mine = [x for x in legs if x["event_id"] == e["id"] and x["method"] == "two-sided"]
        def main_line(market, side=None):
            opts = [x for x in mine if x["market"] == market and (side is None or x["side"] == side)]
            return min(opts, key=lambda x: (abs(x["hit"] - 0.5), -x["books"]))["pick"] if opts else ""
        when = odds.kickoff(e).astimezone(odds.ET).strftime("%a %I:%M %p")
        lines = [main_line("spreads", e["home_team"]), main_line("totals", "Over")]
        win = sorted((x for x in mine if x["market"] == "h2h"), key=lambda x: -x["hit"])
        if win:
            lines.insert(0, " / ".join(f"{x['side']} {pct(x['hit'])}" for x in win))
        print(f"\n{g['sport'].upper()}: {pricing.matchup(g)}  {when} ET  |  " + "  |  ".join(x for x in lines if x))
        if g["sport"] != "nfl":
            continue
        print(f"  rest days: {g['away']} {g['away_rest']}, {g['home']} {g['home_rest']}")
        w = g["weather"]
        if w:
            print(f"  weather: {w['temp_f']}F, wind {w['wind_mph']} mph (gusts {w['gust_mph']}), rain {w['rain_pct']}%")
        elif g["outdoors"]:
            print("  weather: forecast unavailable")
        for t in (g["away"], g["home"]):
            if t in ctx["qb_change"]:
                q = ctx["qb_change"][t]
                print(f"  {t} QB: {q['now']} listed first, {q['last_game']} played last game. Verify.")
            hurt = [i for i in ctx["injuries"].values() if i["team"] == t and i["pos"] in
                    ("QB", "RB", "WR", "TE", "T", "G", "C", "CB") and i["status"]]
            if hurt:
                print(f"  {t}: " + "; ".join(f"{i['name']} {i['status']}" for i in hurt))


def c_legs(a):
    _, _, legs = load()
    if a.search:
        words = nfl.norm(a.search).split() or [a.search.lower()]
        legs = [x for x in legs if all(
            w in nfl.norm(
                f"{x['pick']} {x['player'] or ''} {x['game']} {x['home']} {x['away']} {x['market'].replace('_', ' ')} {x['sport']}").split()
            for w in words)]
    if a.style:
        lo, hi = map(pricing.from_american, config()["price_bands"][a.style])
        legs = [x for x in legs if lo - 1e-9 <= x["price"] <= hi + 1e-9]
    if not legs:
        raise BetbotError("No priced legs match that. It may not be offered by enough books yet.")
    for x in legs[:a.top]:
        show_leg(x)
    if len(legs) > a.top:
        print(f"... {len(legs) - a.top} more")


def c_ticket(a):
    cfg = config()
    stake = a.stake or cfg["default_stake"]
    spent = db.spent_this_month()
    if not a.paper and spent + stake > cfg["monthly_cap"]:
        raise BetbotError(f"${stake:g} would pass your ${cfg['monthly_cap']:g} monthly cap (${spent:g} already bet). "
                          "Only you can change it, in config.json.")
    snap, _, legs = load()
    drop = [d.lower() for d in a.exclude]
    kept = [x for x in legs if x["id"] in a.include or not any(
        d == x["id"] or d in f"{x['pick']} {x['home']} {x['away']} {x['game']}".lower() for d in drop)]
    picks = ticket.build(kept, cfg, a.legs, a.payout, stake, a.style, a.include, a.per_game)
    s = ticket.summary(picks, stake)
    write_json(DRAFT, {"odds_at": snap["fetched_at"],
                       "request": {k: getattr(a, k) for k in
                                   ("legs", "payout", "style", "include", "exclude", "per_game")},
                       "idea": a.idea, "legs": picks, "summary": s})
    for x in picks:
        show_leg(x)
    show_summary(s)
    if a.payout and abs(s["payout"] / a.payout - 1) > 0.15:
        print(f"NOTE: ${a.payout:g} wasn't reachable with these games and rules. This is the closest.")
    print("\nDraft only. Not logged until save.")


def c_save(a):
    cfg = config()
    done = db.paper_today() if a.paper else 0
    if done >= cfg["paper"]["max_tickets"]:
        raise BetbotError(f"Today's {done} paper tickets are already logged.")
    draft = read_json(DRAFT, "There is no draft ticket. Run ticket first.")
    path = Path(a.notes)
    notes = read_json(path, f"Can't find the notes file {path}.")
    _, _, legs = load()
    # Keep the best alternatives too, so results can teach us more than one ticket would.
    # Outside the NFL, props have to be looked up by hand, so only game lines are kept.
    seen, others = set(), []
    for x in legs:
        key = (x["event_id"], x["market"], x["player"])
        if key not in seen and (x["sport"] == "nfl" or not x["player"]):
            seen.add(key)
            others.append(x)
    want, stake = draft["request"], draft["summary"]["stake"]
    try:
        picks = ticket.build(legs, cfg, want["legs"], want["payout"], stake, want["style"], (), want["per_game"])
        baseline = (picks, ticket.summary(picks, stake))
    except BetbotError:
        baseline = None
    # Passed-over legs are kept once a day for paper tickets, not once per ticket.
    tid = db.save(draft, notes, legs, [] if done else others[:60], baseline, a.paper)
    DRAFT.unlink()
    print(f"Logged as {'paper ' if a.paper else ''}ticket {tid}." + (" A math-only version was logged to compare against." if baseline else ""))


def c_log(a):
    if a.id is None:
        rows = db.tickets(paper=a.paper)
        if not rows:
            print("No tickets logged yet.")
        for t in rows:
            pay, stake = t["placed_payout"] or t["est_payout"], t["placed_stake"] or t["stake"]
            end = f"cashed out ${t['cashed_out']:g}" if t["cashed_out"] else t["result"] or "open"
            print(f"#{t['id']}  {t['created_at'][:10]}  {t['sports']}  {t['n']} legs  ${stake:g} to win "
                  f"${pay:,.0f}  {t['status']}, {end}")
        return
    t, legs = db.ticket(a.id)
    status = "PAPER, never bet" if t["paper"] else t["status"]
    print(f"Ticket {t['id']} ({t['kind'].replace('_', ' ')}): {status}, {t['result'] or 'open'}. {t['summary'] or ''}")
    if t["idea"]:
        print(f"Your idea: {t['idea']}")
    for x in legs:
        mark = "REJECTED " if x["role"] == "rejected" else ""
        got = f", {x['result'].upper()}" if x["result"] else ""
        got += f" ({x['actual']:g})" if x["result"] and x["actual"] is not None else ""
        print(f"\n{mark}{x['pick']} ({pricing.american(x['price'])}, books {pct(x['hit'])}, Claude {pct(x['ai_hit'])}, "
              f"{x['game']}){got}")
        if x["reason"]:
            print(f"  Why: {x['reason']}")
        if x["risk"]:
            print(f"  Risk: {x['risk']}")
        for s in json.loads(x["sources"]):
            print(f"  {s}")


def c_grade(a):
    r = grade.grade_all()
    print(f"Graded {r['graded']} legs automatically.")
    for n in r["notes"]:
        print(f"  Problem: {n}")
    left = grade.pending()
    if left:
        print(f"{len(left)} still need a result looked up. Run pending to list them.")


def c_auto(a):
    """Silent unless there is something to review. A scheduled check hands the text to Claude."""
    n = grade.news(mark=a.mark)
    if a.mark or not any(n.values()):
        return
    print(f"Automatic betting review: {n['graded']} newly graded legs, {n['pending']} waiting for a result.\n"
          "Follow 'Automatic review' in PARLAY.md: look up anything in `betbot pending` and settle it, "
          "read `betbot report` and `betbot log` for the finished tickets, update LESSONS.md as allowed there, "
          "then send a short summary of the real tickets only, under 80 words.")


def c_paper(a):
    """The silent daily run: what Claude should do about paper tickets. Prints nothing if there is nothing."""
    if a.mark:
        grade.news(mark=True, practice=True)
        return
    steps = []
    if not a.no_review and any(grade.news(practice=True).values()):
        steps.append("Review first: follow 'Automatic review' in PARLAY.md for the paper results "
                     "(`betbot grade`, `betbot pending`, `betbot settle`, `betbot --paper log`, LESSONS.md).")
    done = db.paper_today()
    if done < 2:  # two is enough; a rerun after a failure tops up to three at most
        try:
            snap = paper.pull()
            games = sorted({f"{e['sport']}: {e['away_team']} vs {e['home_team']}" for e in snap["events"]
                            if odds.kickoff(e) > datetime.now(timezone.utc)})
            if not games:
                raise BetbotError("Today's paper games have all started.")
            steps.append(f"Then build {2 - done} to {config()['paper']['max_tickets'] - done} paper tickets as "
                         "'Daily paper tickets' in PARLAY.md says. Games loaded:\n" + "\n".join(games))
        except BetbotError as e:
            print(f"No new paper tickets: {e}", file=sys.stderr)
    if steps:
        print("Daily paper run. Nobody reads this live and no message is sent. Read PARLAY.md and LESSONS.md.\n"
              + "\n".join(steps))


def c_pending(a):
    rows = grade.pending(a.all)
    if not rows:
        print("Nothing to look up.")
    game = None
    for x in rows:
        if x["event_id"] != game:
            game = x["event_id"]
            print(f"\n{x['sport'].upper()}: {x['away']} vs {x['home']} (home), {x['kickoff'][:10]}  event_id {game}")
        print(f"  leg_id {x['leg_id']}  {x['pick']}")


def c_settle(a):
    path = Path(a.file)
    print(f"Recorded {grade.settle(read_json(path, f'Cannot find {path}.'))} results.")


def c_report(a):
    r = grade.report()
    if not r["legs"]:
        print("No graded legs yet.")
        return
    line = lambda name, s: print(f"  {name:<22}" + (
        f"n {s['n']:>4}   said {pct(s['said'])}   happened {pct(s['happened'])}   error {s['brier']:.3f}" if s else "nothing yet"))
    print(f"{r['legs']} different legs graded. Lower error is better.")
    if r["legs"] < 500:
        print(f"Early days: with {r['legs']} legs, the overall hit rate can be off by "
              f"{98 / r['legs'] ** 0.5:.0f} points from luck alone. Smaller groups swing more.")
    print("\nDo legs hit as often as promised?")
    for s in r["bands"]:
        line(f"around {pct(s['said'])}", s)
    print("\nIs Claude better than the sportsbooks? (same legs)")
    line("Sportsbooks", r["ai_vs_books"]["books"])
    line("Claude", r["ai_vs_books"]["ai"])
    print("\nIs the stats model better than the sportsbooks? (same legs)")
    line("Sportsbooks", r["model_vs_books"]["books"])
    line("Stats model", r["model_vs_books"]["model"])
    print("\nDoes the research help? Compare happened with said.")
    line("Picked by Claude", r["by_role"]["ticket"])
    line("Rejected by Claude", r["by_role"]["rejected"])
    line("Math only", r["by_role"]["math_only"])
    print("\nBy sport")
    for name, s in r["by_sport"].items():
        line(name, s)
    t, m = r["tickets"], r["money"]
    print(f"\nTickets won: researched {t['researched']['won']} of {t['researched']['settled']}, "
          f"paper {t['paper']['won']} of {t['paper']['settled']}, "
          f"math only {t['math_only']['won']} of {t['math_only']['settled']}")
    print(f"Real money: {m['tickets']} finished bets, ${m['staked']:,.2f} in, ${m['returned']:,.2f} back")


def c_placed(a):
    db.placed(a.id, a.stake, a.payout)
    print(f"Ticket {a.id} marked as placed: ${a.stake:g} to win ${a.payout:,.2f}.")


def c_cashout(a):
    db.cashed(a.id, a.amount)
    print(f"Ticket {a.id}: cashed out for ${a.amount:,.2f}.")


def c_passed(a):
    db.passed(a.id)
    print(f"Ticket {a.id} marked as not placed.")


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):  # Windows consoles often default to cp1252
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    p = argparse.ArgumentParser(prog="betbot")
    p.add_argument("--paper", action="store_true", help="work on paper tickets, with their own odds files")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, fn, text):
        s = sub.add_parser(name, help=text)
        s.set_defaults(fn=fn)
        return s

    add("status", c_status, "key, odds age, credits, monthly spend")
    add("check", c_check, "test the odds key and connection, free")
    s = add("sports", c_sports, "what's on, free")
    s.add_argument("--sports", type=words, help="nfl,nba,ufc")
    s.add_argument("--days", default="all", help="today | tomorrow | friday,saturday | all")
    s.add_argument("--games", type=words, help="only these teams or fighters")
    s = add("refresh", c_refresh, "pull odds, plus NFL stats, injuries and weather")
    s.add_argument("--sports", type=words, help="nfl,nba,ufc or an Odds API sport key")
    s.add_argument("--days", default="all", help="today | tomorrow | friday,saturday | all")
    s.add_argument("--games", type=words, help="only these teams or fighters, comma separated")
    s.add_argument("--quick", action="store_true", help="winner, spread and total only")
    s.add_argument("--plan", action="store_true", help="show games and credit cost only")
    s.add_argument("--yes", action="store_true", help="allow a refresh over the credit limit")
    add("slate", c_slate, "games, lines, weather, injuries, QB changes")
    s = add("legs", c_legs, "ranked legs")
    s.add_argument("--search", help="player, team or market words")
    s.add_argument("--style", choices=config()["price_bands"])
    s.add_argument("--top", type=int, default=15)
    s = add("ticket", c_ticket, "draft a parlay")
    s.add_argument("--legs", type=int)
    s.add_argument("--payout", type=float, help="target total return in dollars")
    s.add_argument("--stake", type=float)
    s.add_argument("--style", choices=config()["price_bands"])
    s.add_argument("--include", nargs="*", default=[], help="leg ids that must be on it")
    s.add_argument("--exclude", nargs="*", default=[], help="leg ids, player names or teams to avoid")
    s.add_argument("--per-game", type=int, choices=[1, 2])
    s.add_argument("--idea", help="what the user said they were thinking")
    s = add("save", c_save, "log the draft with reasons")
    s.add_argument("--notes", required=True)
    s = add("log", c_log, "list tickets, or show one")
    s.add_argument("id", type=int, nargs="?")
    s = add("placed", c_placed, "record the real stake and payout")
    s.add_argument("id", type=int)
    s.add_argument("--stake", type=float, required=True)
    s.add_argument("--payout", type=float, required=True)
    s = add("cashout", c_cashout, "record a cash-out")
    s.add_argument("id", type=int)
    s.add_argument("--amount", type=float, required=True)
    add("grade", c_grade, "grade finished legs automatically")
    s = add("auto", c_auto, "grade, and say if there is anything to review")
    s.add_argument("--mark", action="store_true", help="record that the review was queued")
    s = add("paper", c_paper, "pull today's paper odds and say what to do")
    s.add_argument("--mark", action="store_true", help="record that paper results were reviewed")
    s.add_argument("--no-review", action="store_true", help="a real review is already queued")
    s = add("pending", c_pending, "finished legs that need a result looked up")
    s.add_argument("--all", action="store_true", help="include legs that were only passed over")
    s = add("settle", c_settle, "record looked-up results from a JSON file")
    s.add_argument("--file", required=True)
    add("report", c_report, "are the picks any good?")
    s = add("passed", c_passed, "record that a ticket was not bet")
    s.add_argument("id", type=int)

    a = p.parse_args(argv)
    global DRAFT
    kept = odds.SNAPSHOT, context.CONTEXT, DRAFT
    if a.paper or a.cmd == "paper":
        odds.SNAPSHOT, context.CONTEXT, DRAFT = (
            paper.folder() / n for n in ("odds_latest.json", "context.json", "draft.json"))
    try:
        a.fn(a)
    except BetbotError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    finally:
        odds.SNAPSHOT, context.CONTEXT, DRAFT = kept
    return 0


if __name__ == "__main__":
    sys.exit(main())
