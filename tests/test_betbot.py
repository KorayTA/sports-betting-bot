import json
import math
from datetime import datetime, timedelta, timezone

import pytest

from betbot import __main__ as cli
from betbot import context, db, grade, model, nfl, odds, paper, pricing, settings, ticket
from tests.fake_odds import event, winner_only

CFG = settings.config()
NOW = datetime.now(timezone.utc)
GAMES = [("KC", "Kansas City Chiefs", "LV", "Las Vegas Raiders"), ("BUF", "Buffalo Bills", "MIA", "Miami Dolphins"),
         ("DET", "Detroit Lions", "CHI", "Chicago Bears"), ("PHI", "Philadelphia Eagles", "DAL", "Dallas Cowboys"),
         ("SF", "San Francisco 49ers", "SEA", "Seattle Seahawks"), ("TB", "Tampa Bay Buccaneers", "ATL", "Atlanta Falcons")]


def player(name, team, pos="WR", yds=(70, 60, 80, 75, 65, 70), **kw):
    st = {k: [0] * len(yds) for k in model.STATS} | {"receiving_yards": list(yds)}
    return {"name": name, "team": team, "pos": pos, "roster": "ACT", "weeks": [], "changed_team": False,
            "stats": st, "use": {k: [9] * len(yds) for k in model.STATS}} | kw


@pytest.fixture
def world(tmp_path, monkeypatch):
    for mod, name, path in ((odds, "SNAPSHOT", "odds.json"), (context, "CONTEXT", "ctx.json"), (cli, "DRAFT", "draft.json")):
        monkeypatch.setattr(mod, name, tmp_path / path)
    monkeypatch.setattr(db, "DATA", tmp_path)
    start = (NOW + timedelta(days=1)).strftime("%Y-%m-%dT%H:00:00Z")
    late = (NOW + timedelta(days=1, hours=4)).strftime("%Y-%m-%dT%H:00:00Z")
    events, games = [], {}
    for i, (h, hn, a, an) in enumerate(GAMES):
        props = [(f"Star {h}", "player_reception_yds", 60.5, 0.6), (f"Star {h}", "player_anytime_td", None, 0.4)]
        events.append(event(f"e{i}", hn, an, late if i > 3 else start, props=props))
        games[f"e{i}"] = {"sport": "nfl", "home": h, "away": a, "week": 17, "home_rest": 7, "away_rest": 7, "outdoors": False, "weather": None}
    ctx = {"season": 2026, "week": 17, "games": games, "allowed": {}, "injuries": {}, "qb_change": {},
           "injury_report": "current", "players": {nfl.norm(f"Star {g[0]}"): [player(f"Star {g[0]}", g[0])] for g in GAMES}}
    snap = {"fetched_at": NOW.isoformat(), "credits_left": "400", "events": events}
    settings.write_json(odds.SNAPSHOT, snap)
    settings.write_json(context.CONTEXT, ctx)
    return snap, ctx, tmp_path


def legs_of(world):
    return pricing.candidates(world[0], world[1], CFG)


def test_margin_is_removed_and_sides_sum_to_one(world):
    legs = legs_of(world)
    sides = {x["side"]: x for x in legs if x["event_id"] == "e0" and x["market"] == "h2h"}
    assert sum(x["hit"] for x in sides.values()) == pytest.approx(1, abs=0.01)
    for x in legs:
        assert x["hit"] * x["price"] < 1.03, "consensus legs should not look like free money"


def test_opposite_spread_uses_the_flipped_line(world):
    legs = {(x["side"], x["point"]): x for x in legs_of(world) if x["event_id"] == "e0" and x["market"] == "spreads"}
    a, b = legs["Kansas City Chiefs", -3.0], legs["Las Vegas Raiders", 3.0]
    assert a["method"] == b["method"] == "two-sided"
    assert a["hit"] + b["hit"] == pytest.approx(1, abs=0.01)
    assert legs["Kansas City Chiefs", 6.0]["hit"] > a["hit"]


def test_cutoffs_are_never_better_than_the_quote(world):
    for x in legs_of(world):
        if x["worst_line"] is None:
            continue
        easier_high = x["side"] == "Under" or x["market"] == "spreads"
        assert x["worst_line"] <= x["point"] if easier_high else x["worst_line"] >= x["point"]


def test_out_players_are_dropped_and_questionable_flagged(world):
    snap, ctx, _ = world
    ctx["injuries"] = {"star kc|KC": {"status": "Out", "injury": "Knee"}, "star buf|BUF": {"status": "Questionable", "injury": "Hip"}}
    legs = pricing.candidates(snap, ctx, CFG)
    assert not [x for x in legs if x["player"] == "Star KC"]
    assert all("Questionable (Hip)" in x["flags"] for x in legs if x["player"] == "Star BUF")


def test_name_matching():
    assert nfl.norm("A.J. Brown") == nfl.norm("AJ Brown")
    assert nfl.norm("Marvin Harrison Jr.") == nfl.norm("Marvin Harrison")
    assert nfl.norm("Amon-Ra St. Brown") == "amon ra st brown"


@pytest.mark.parametrize("kw", [{"n": 4}, {"payout": 100}, {"n": 5, "payout": 200}])
def test_ticket_matches_request(world, kw):
    picks = ticket.build(legs_of(world), CFG, stake=10, **kw)
    s = ticket.summary(picks, 10)
    if "n" in kw:
        assert len(picks) == kw["n"]
    if "payout" in kw:
        assert s["payout"] == pytest.approx(kw["payout"], rel=0.12)
    assert len({x["event_id"] for x in picks}) == len(picks)
    assert s["hit"] == pytest.approx(math.prod(x["hit"] for x in picks))
    assert s["windows"][-1]["alive_after"] == pytest.approx(s["hit"], abs=1e-3)


def test_search_beats_or_ties_brute_force(world):
    legs = [x for x in legs_of(world) if x["event_id"] in ("e0", "e1", "e2")]
    got = ticket.build(legs, CFG, n=2)
    lo, hi = map(pricing.from_american, CFG["price_bands"]["balanced"])
    pool = [x for x in legs if lo <= x["price"] <= hi]
    best = max(a["score"] + b["score"] for a in pool for b in pool if a["event_id"] < b["event_id"])
    assert sum(x["score"] for x in got) == pytest.approx(best)


def test_user_pick_is_kept_and_impossible_requests_explain(world):
    legs = legs_of(world)
    mine = next(x for x in legs if x["market"] == "player_anytime_td")
    assert mine in ticket.build(legs, CFG, n=4, include=[mine["id"]])
    assert len(ticket.build(legs, CFG, n=8, per_game=2)) == 8
    with pytest.raises(settings.BetbotError, match="Only 6 legs"):
        ticket.build(legs, CFG, n=10)


def test_day_filter():
    mon = datetime(2026, 12, 28, 17, tzinfo=timezone.utc)
    ev = [{"id": str(i), "commence_time": t} for i, t in enumerate(
        ["2027-01-01T01:15:00Z", "2027-01-03T18:00:00Z", "2027-01-04T01:20:00Z", "2027-01-05T01:15:00Z", "2027-01-10T18:00:00Z"])]
    ev = [{**e, "home_team": "H", "away_team": "A"} for e in ev]
    assert [e["id"] for e in odds.pick_events(ev, "sunday", mon)] == ["1", "2"]  # Sunday night is Monday in UTC
    assert [e["id"] for e in odds.pick_events(ev, "all", mon)] == ["0", "1", "2"]


def test_full_flow_and_cap(world, capsys, monkeypatch):
    tmp = world[2]
    assert cli.main(["ticket", "--legs", "4", "--idea", "I like KC"]) == 0
    draft = json.loads(cli.DRAFT.read_text())
    notes = {"summary": "test", "legs": {}}
    (tmp / "n.json").write_text(json.dumps(notes))
    assert cli.main(["save", "--notes", str(tmp / "n.json")]) == 1  # no reasons, no log
    on = {x["id"] for x in draft["legs"]}
    reject = next(x["id"] for x in legs_of(world) if x["id"] not in on)
    notes["legs"] = {i: {"reason": "because", "ai_hit": 0.6, "sources": ["https://example.com"]} for i in on}
    notes["rejected"] = {reject: {"reason": "starter resting"}}
    (tmp / "n.json").write_text(json.dumps(notes))
    assert cli.main(["save", "--notes", str(tmp / "n.json")]) == 0
    t, legs = db.ticket(1)
    assert [x["role"] for x in legs].count("ticket") == 4 and t["idea"] == "I like KC"
    assert [x["leg_id"] for x in legs if x["role"] == "rejected"] == [reject]
    assert db.tickets(kind="math_only")[0]["pair_id"] == 1
    assert cli.main(["placed", "1", "--stake", "45", "--payout", "300"]) == 0
    assert db.spent_this_month() == 45
    assert cli.main(["ticket", "--legs", "4"]) == 1
    assert "monthly cap" in capsys.readouterr().err
    assert cli.main(["passed", "1"]) == 0 and db.spent_this_month() == 0
    assert cli.main(["placed", "99", "--stake", "10", "--payout", "300"]) == 1


def test_key_never_appears_in_errors(monkeypatch, capsys):
    monkeypatch.setenv("ODDS_API_KEY", "SECRETKEY")
    def boom(url, params, headers, timeout):
        assert "SECRETKEY" not in url + str(params) and headers["x-api-key"] == "SECRETKEY"
        raise odds.requests.ConnectionError("SECRETKEY")
    monkeypatch.setattr(odds.requests, "get", boom)
    assert cli.main(["refresh"]) == 1 and cli.main(["sports"]) == 1
    assert "SECRETKEY" not in "".join(capsys.readouterr())


def test_cameo_games_do_not_drag_down_a_quarterback():
    full = [220, 240, 200, 260, 230]
    assert model.project("passing_yards", [2] + full, [1] + [30] * 5) == model.project("passing_yards", full, [30] * 5)


def test_model_needs_enough_games():
    assert model.project("receiving_yards", [50, 60], [7, 7]) is None


# ---------- other sports ----------

def other_sports():
    fri = (NOW + timedelta(days=2)).strftime("%Y-%m-%dT%H:00:00Z")
    ev = [winner_only("f1", ("Ann Red", "Bea Blue"), (0.7, 0.3), fri, "ufc", "mma_mixed_martial_arts"),
          winner_only("s1", ("Leeds", "Hull", "Draw"), (0.5, 0.22, 0.28), fri, "epl", "soccer_epl"),
          event("n1", "Boston Celtics", "Miami Heat", fri, -5, 220.5, [("Joe Hoops", "player_points", 24.5, 0.5)],
                sport="nba", key="basketball_nba")]
    return {"events": ev}, context.build(ev)


def test_mixed_sport_ticket(world):
    snap, ctx = other_sports()
    legs = pricing.candidates(snap, ctx, CFG)
    picks = {x["pick"]: x for x in legs}
    assert picks["Ann Red to win"]["game"] == "Bea Blue vs Ann Red"
    assert picks["Ann Red to win"]["hit"] == pytest.approx(0.7, abs=0.02)
    assert picks["Draw"]["hit"] == pytest.approx(0.28, abs=0.02)
    assert sum(picks[p]["hit"] for p in ("Leeds to win", "Hull to win", "Draw")) == pytest.approx(1, abs=0.01)
    assert "Joe Hoops over 24.5 points" in picks and picks["Joe Hoops over 24.5 points"]["flags"] == []
    got = ticket.build(legs, CFG, n=3, style="any")
    assert {x["sport"] for x in got} == {"ufc", "epl", "nba"}


def test_late_main_event_counts_as_saturday():
    fri = datetime(2027, 1, 1, 17, tzinfo=timezone.utc)
    ev = [{"id": "main", "commence_time": "2027-01-03T05:30:00Z", "home_team": "A", "away_team": "B"}]  # 12:30 AM Sunday
    assert odds.pick_events(ev, "saturday", fri) and not odds.pick_events(ev, "sunday", fri)
    assert not odds.pick_events(ev, "all", fri, ["Zed"])


def test_sport_names_and_unsupported_markets(world, monkeypatch):
    assert odds.sport("tennis_atp_us_open")["key"] == "tennis_atp_us_open"
    assert odds.sport("mma_mixed_martial_arts")["name"] == "ufc"
    with pytest.raises(settings.BetbotError):
        odds.sport("curling")
    snap, _ = other_sports()
    asked = []
    def get(path, **p):
        asked.append(p["markets"])
        if "totals" in p["markets"]:
            raise odds.Refused("no totals")
        return [snap["events"][0]], "100"
    monkeypatch.setattr(odds, "_get", get)
    monkeypatch.setattr(odds, "DATA", world[2])
    got = odds.refresh([snap["events"][0]], False)
    assert asked == ["h2h,totals", "h2h"] and got["events"][0]["bookmakers"]


# ---------- grading ----------

def leg(market, side, point=None, sport_key="basketball_nba"):
    return {"market": market, "side": side, "point": point, "home": "H", "away": "A", "sport_key": sport_key}


@pytest.mark.parametrize("x,h,a,want", [
    (leg("h2h", "H"), 100, 90, "won"), (leg("h2h", "A"), 100, 90, "lost"),
    (leg("spreads", "H", -10.5), 100, 90, "lost"), (leg("spreads", "H", -10), 100, 90, "void"),
    (leg("spreads", "A", 10.5), 100, 90, "won"),
    (leg("totals", "Over", 189.5), 100, 90, "won"), (leg("totals", "Under", 189.5), 100, 90, "lost"),
    (leg("totals", "Under", 190), 100, 90, "void"),
    (leg("h2h", "H"), 20, 20, "void"), (leg("h2h", "H", sport_key="soccer_epl"), 1, 1, "lost"),
    (leg("h2h", "Draw", sport_key="soccer_epl"), 1, 1, "won")])
def test_game_grading(x, h, a, want):
    assert grade.grade_game_leg(x, h, a)[0] == want


def test_player_grading():
    assert grade.grade_player_leg({"side": "Over", "point": 24.5}, 25) == "won"
    assert grade.grade_player_leg({"side": "Under", "point": 24.5}, 25) == "lost"
    assert grade.grade_player_leg({"side": "Over", "point": 25}, 25) == "void"
    assert grade.grade_player_leg({"side": "Yes", "point": None}, 0) == "lost"


def test_settle_by_hand_and_report(world, monkeypatch, capsys):
    snap, ctx = other_sports()
    legs = pricing.candidates(snap, ctx, CFG)
    picks = ticket.build(legs, CFG, n=3, style="any")
    draft = {"odds_at": NOW.isoformat(), "legs": picks, "summary": ticket.summary(picks, 10), "request": {}}
    db.save(draft, {"legs": {x["id"]: {"reason": "r", "ai_hit": 0.6} for x in picks}}, legs, legs[:10], None)
    assert grade.pending() == []  # nothing has started
    monkeypatch.setattr(grade, "FINISHED_AFTER", timedelta(days=-9))
    src = "https://example.com"
    with pytest.raises(settings.BetbotError, match="source"):
        grade.settle([{"event_id": "f1", "winner": "Ann Red"}])
    with pytest.raises(settings.BetbotError, match="Winner must be"):
        grade.settle([{"event_id": "f1", "winner": "Annie", "source": src}])
    grade.settle([{"event_id": "f1", "winner": "Ann Red", "source": src},
                  {"event_id": "s1", "home_score": 2, "away_score": 2, "source": src},
                  {"event_id": "n1", "home_score": 110, "away_score": 100, "source": src}])
    t, rows = db.ticket(1)
    results = {x["pick"]: x["result"] for x in rows}
    if "Ann Red to win" in results:
        assert results["Ann Red to win"] == "won"
    r = grade.report()
    assert r["legs"] >= 3 and r["ai_vs_books"]["ai"]["n"] >= 1
    assert cli.main(["report"]) == 0 and "Is Claude better" in capsys.readouterr().out


def test_cash_out_counts_as_money_back(world):
    legs = legs_of(world)
    picks = ticket.build(legs, CFG, n=2)
    draft = {"odds_at": "x", "legs": picks, "summary": ticket.summary(picks, 10), "request": {}}
    db.save(draft, {"legs": {x["id"]: {"reason": "r", "ai_hit": 0.6} for x in picks}}, legs, [], None)
    with pytest.raises(settings.BetbotError):
        db.cashed(1, 50)
    db.placed(1, 10, 200)
    db.cashed(1, 50)
    assert grade.report()["money"] == {"tickets": 1, "staked": 10, "returned": 50}


def test_first_run_makes_a_blank_key_file(tmp_path, monkeypatch):
    monkeypatch.delenv("ODDS_API_KEY", raising=False)
    monkeypatch.setattr(settings, "ROOT", tmp_path)
    with pytest.raises(settings.BetbotError):
        settings.api_key()
    assert (tmp_path / ".env").read_text() == "ODDS_API_KEY=\n"
    (tmp_path / ".env").write_text("\ufeffODDS_API_KEY= abc \n", encoding="utf-8")  # Notepad can add a BOM
    assert settings.api_key() == "abc"


class Reply:
    def __init__(self, status, body):
        self.status_code, self.body, self.ok, self.headers, self.text = status, body, status < 400, {}, "SECRETKEY"

    def json(self):
        if self.body is None:
            raise ValueError
        return self.body


@pytest.mark.parametrize("status,body,want", [
    (401, {"error_code": "INVALID_KEY"}, "doesn't recognize this key"),
    (401, {"error_code": "OUT_OF_USAGE_CREDITS"}, "credits are used up"),
    (401, {"error_code": "MISSING_KEY"}, "didn't reach"),
    (429, {"error_code": "EXCEEDED_FREQ_LIMIT"}, "Too many requests"),
    (503, None, "had a problem")])
def test_errors_say_what_is_wrong(monkeypatch, capsys, status, body, want):
    monkeypatch.setenv("ODDS_API_KEY", "SECRETKEY")
    monkeypatch.setattr(odds.requests, "get", lambda *a, **k: Reply(status, body))
    assert cli.main(["check"]) == 1
    err = capsys.readouterr().err
    assert want in err and f"HTTP {status}" in err and "SECRETKEY" not in err


def test_check_lists_sports_in_season(monkeypatch, capsys):
    monkeypatch.setenv("ODDS_API_KEY", "x")
    monkeypatch.setattr(odds.requests, "get", lambda *a, **k: Reply(200, [{"key": "basketball_nba", "active": True}]))
    assert cli.main(["check"]) == 0 and "In season now: nba" in capsys.readouterr().out


def test_injuries_use_each_games_own_week(monkeypatch):
    """A Monday game and the next Sunday's games are in different NFL weeks."""
    import polars as pl

    hurt = lambda week, team, name: {"week": week, "team": team, "full_name": name, "position": "WR",
                                     "report_status": "Questionable", "practice_status": None,
                                     "report_primary_injury": "Ribs", "practice_primary_injury": None}

    class Fake:
        def load_schedules(self, seasons):
            return pl.DataFrame([
                {"home_team": "DET", "away_team": "NYG", "gameday": "2026-12-28", "week": 16},
                {"home_team": "CHI", "away_team": "DET", "gameday": "2027-01-03", "week": 17}])

        def load_player_stats(self, seasons):
            cols = dict.fromkeys(["rushing_tds", "receiving_tds", "season", "week", "attempts"], pl.Int64)
            cols |= dict.fromkeys(["opponent_team", "position_group", "team", "player_id",
                                   "player_display_name"], pl.String)
            cols |= {s: pl.Float64 for s in nfl.STATS if s != "touchdowns"}
            cols |= {s["use"]: pl.Float64 for s in nfl.STATS.values() if s["use"] and s["use"] not in cols}
            return pl.DataFrame(schema=cols)

        def load_rosters(self, seasons):
            return pl.DataFrame(schema={"gsis_id": pl.String, "team": pl.String, "status": pl.String, "week": pl.Int64})

        def load_depth_charts(self, seasons):
            return pl.DataFrame(schema={"pos_abb": pl.String, "pos_rank": pl.Int64, "team": pl.String,
                                        "player_name": pl.String, "dt": pl.String})

        def load_injuries(self, seasons):
            return pl.DataFrame([hurt(16, "NYG", "Monday Guy"), hurt(17, "CHI", "Sunday Guy")])

    monkeypatch.setattr(nfl, "_load", Fake)
    monkeypatch.setattr(nfl, "wind", lambda *a: None)
    event = lambda i, home, away, when: {"id": i, "home_team": home, "away_team": away, "commence_time": when}
    ctx = nfl.build([
        event("mon", "Detroit Lions", "New York Giants", "2026-12-29T01:15:00Z"),
        event("sun", "Chicago Bears", "Detroit Lions", "2027-01-03T21:25:00Z")])
    assert set(ctx["injuries"]) == {"monday guy|NYG", "sunday guy|CHI"}


def test_auto_speaks_only_when_there_is_something_new(world, monkeypatch, capsys):
    snap, ctx = other_sports()
    legs = pricing.candidates(snap, ctx, CFG)
    picks = ticket.build(legs, CFG, n=3, style="any")
    draft = {"odds_at": NOW.isoformat(), "legs": picks, "summary": ticket.summary(picks, 10), "request": {}}
    db.save(draft, {"legs": {x["id"]: {"reason": "r", "ai_hit": 0.6} for x in picks}}, legs, [], None)
    monkeypatch.setattr(odds, "final_scores", lambda key: {})

    def auto(*args):
        assert cli.main(["auto", *args]) == 0
        return capsys.readouterr().out

    assert auto() == ""  # nothing has started yet
    monkeypatch.setattr(grade, "FINISHED_AFTER", timedelta(days=-9))
    first = auto()
    assert "betbot pending" in first and "LESSONS.md" in first
    assert auto() == first  # keeps asking until the job is confirmed queued
    assert auto("--mark") == ""
    assert auto() == ""
    grade.settle([{"event_id": "f1", "winner": "Ann Red", "source": "https://example.com"}])
    assert "betbot report" in auto()


def save_paper(world, **kw):
    legs = [x for x in legs_of(world) if not x["player"]]
    picks = ticket.build(legs, CFG, n=3, style="any")
    draft = {"odds_at": NOW.isoformat(), "legs": picks, "summary": ticket.summary(picks, 10), "request": {}}
    notes = {"legs": {x["id"]: {"reason": "r", "ai_hit": 0.6} for x in picks}}
    return db.save(draft, notes, legs, [], (picks, draft["summary"]), **kw)


def test_paper_tickets_are_graded_but_never_count_as_bets_or_news(world, monkeypatch, capsys):
    tid = save_paper(world, paper=True)
    assert db.tickets() == [] and db.tickets(paper=True)[0]["id"] == tid and db.paper_today() == 1
    for act in (lambda: db.placed(tid, 10, 30), lambda: db.passed(tid)):
        with pytest.raises(settings.BetbotError, match="Paper"):
            act()
    assert db.spent_this_month() == 0
    monkeypatch.setattr(grade, "FINISHED_AFTER", timedelta(days=-9))
    monkeypatch.setattr(grade, "_nfl_results", lambda season: ({(17, h, a): (30, 10) for h, _, a, _ in GAMES}, {}, {}))
    assert not any(grade.news().values())
    assert cli.main(["auto"]) == 0 and capsys.readouterr().out == ""
    assert grade.news(practice=True)["graded"] > 0
    grade.news(mark=True, practice=True)
    assert grade.news(practice=True)["graded"] == 0
    assert grade.report()["legs"] > 0
    assert grade.report()["money"]["tickets"] == 0


def test_old_database_gets_the_paper_column_without_losing_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATA", tmp_path)
    import sqlite3
    con = sqlite3.connect(tmp_path / "bets.db")
    con.executescript(db.SCHEMA)
    con.execute("INSERT INTO tickets (created_at) VALUES (?)", (db.now(),))
    con.commit()
    con.close()
    assert [t["paper"] for t in db.tickets()] == [0]


def test_credit_budget_and_reserve(world, monkeypatch):
    limits = CFG["paper"]
    monkeypatch.setattr(odds, "credits_left", lambda: 400)
    assert paper.room() == limits["daily_credits"]
    paper.spend(7)
    assert paper.room() == limits["daily_credits"] - 7
    monkeypatch.setattr(odds, "credits_left", lambda: limits["reserve"] + 1)
    assert paper.room() == 1
    monkeypatch.setattr(odds, "credits_left", lambda: limits["reserve"] - 50)
    assert paper.room() == 0
    monkeypatch.setattr(odds, "credits_left", lambda: None)
    assert paper.room() == 0


def test_paper_only_scores_respect_budget_and_are_reused(world, monkeypatch):
    calls = []
    monkeypatch.setattr(odds, "final_scores", lambda key: calls.append(key) or {"g": (1, 0)})
    monkeypatch.setattr(odds, "credits_left", lambda: 10)
    old = [{"event_id": "g", "kickoff": (NOW - timedelta(days=1)).isoformat()}]
    with pytest.raises(settings.BetbotError):
        paper.scores("basketball_nba", old, real=False)
    assert paper.scores("basketball_nba", old, real=True) == {"g": (1, 0)}
    paper.scores("basketball_nba", old, real=False)
    assert calls == ["basketball_nba"] and paper.spent_today() == paper.SCORES_COST


@pytest.mark.parametrize("day", range(20))
def test_paper_plan_never_exceeds_budget(day):
    found = {n: [{"id": f"{n}{i}", "sport": n} for i in range(3)] for n in ("nfl", "nba", "nhl", "ufc")}
    for budget in range(0, 11):
        events, props, cost = paper._choose(found, budget, day)
        names = {e["sport"] for e in events}
        assert cost <= budget
        assert cost == sum(len(odds.sport(n)["main"]) for n in names) + sum(map(len, props.values()))


def test_paper_run_uses_its_own_files_and_stays_within_budget(world, monkeypatch, capsys):
    snap, ctx, tmp = world
    before = odds.SNAPSHOT.read_text()
    start = (NOW + timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    monkeypatch.setattr(paper, "today", lambda: odds.bet_date(NOW + timedelta(minutes=30)))
    monkeypatch.setattr(odds, "credits_left", lambda: 400)
    monkeypatch.setattr(odds, "check", lambda: ["nba"])
    monkeypatch.setattr(odds, "upcoming", lambda name, days: [{"id": "n1", "sport": "nba", "sport_key": "basketball_nba",
                        "home_team": "Home", "away_team": "Away", "commence_time": start}])
    pulls = []

    def fake_refresh(events, quick, props):
        pulls.append(props)
        out = {"fetched_at": NOW.isoformat(), "events": events, "credits_left": "397", "failed": []}
        settings.write_json(odds.SNAPSHOT, out)
        return out

    monkeypatch.setattr(odds, "refresh", fake_refresh)
    for _ in range(2):
        assert cli.main(["paper"]) == 0
        assert "paper tickets" in capsys.readouterr().out
    assert len(pulls) == 1 and paper.spent_today() <= CFG["paper"]["daily_credits"]
    assert odds.SNAPSHOT.read_text() == before and (tmp / "paper" / "odds_latest.json").exists()
    assert cli.main(["--paper", "refresh"]) == 1
