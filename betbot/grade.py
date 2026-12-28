"""Work out what happened to each logged leg, then to each ticket, then whether the picks are any good."""
from contextlib import closing
from datetime import datetime, timedelta, timezone

from . import db, nfl, odds, paper
from .db import connect, now
from .model import MARKET_STAT
from .settings import BetbotError, read_json, write_json

FINISHED_AFTER = timedelta(hours=4)


def compare(value: float, line: float) -> str:
    return "void" if value == line else "won" if value > line else "lost"


def grade_game_leg(leg: dict, home: float, away: float) -> tuple:
    """(result, number that decided it) for winner, spread and total legs."""
    if leg["market"] == "totals":
        r = compare(home + away, leg["point"])
        flip = {"won": "lost", "lost": "won", "void": "void"}
        return (r if leg["side"] == "Over" else flip[r]), home + away
    if leg["market"] == "h2h" and leg["side"] == "Draw":
        return ("won" if home == away else "lost"), home - away
    margin = home - away if leg["side"] == leg["home"] else away - home
    if leg["market"] == "spreads":
        return compare(margin + leg["point"], 0), margin
    if margin == 0:  # a draw loses in soccer; elsewhere a tie refunds the bet
        return ("lost" if leg["sport_key"].startswith("soccer") else "void"), 0
    return ("won" if margin > 0 else "lost"), margin


def grade_player_leg(leg: dict, actual: float) -> str:
    if leg["side"] == "Yes":
        return "won" if actual >= 1 else "lost"
    r = compare(actual, leg["point"])
    return r if leg["side"] == "Over" else {"won": "lost", "lost": "won", "void": "void"}[r]


def _open_legs(con) -> list:
    cutoff = datetime.now(timezone.utc) - FINISHED_AFTER
    return [dict(r) for r in con.execute(
                "SELECT l.*, t.paper FROM legs l JOIN tickets t ON t.id=l.ticket_id WHERE l.result IS NULL")
            if datetime.fromisoformat(r["kickoff"].replace("Z", "+00:00")) < cutoff]


def _set(con, leg, result, actual, source):
    con.execute("UPDATE legs SET result=?, actual=?, result_source=?, graded_at=? WHERE id=?",
                (result, actual, source, now(), leg["id"]))


def _nfl_results(season: int) -> tuple:
    """Final scores, player stats and who took a snap, all free from nflverse."""
    import polars as pl
    src = nfl._load()
    scores = {(g["week"], g["home_team"], g["away_team"]): (g["home_score"], g["away_score"])
              for g in src.load_schedules([season]).iter_rows(named=True) if g["home_score"] is not None}
    stats = {}
    frame = src.load_player_stats([season]).with_columns(
        (pl.col("rushing_tds").fill_null(0) + pl.col("receiving_tds").fill_null(0)).alias("touchdowns"))
    for r in frame.iter_rows(named=True):
        stats[r["week"], r["team"], nfl.norm(r["player_display_name"])] = r
    snaps = {}
    for r in src.load_snap_counts([season]).iter_rows(named=True):
        snaps.setdefault((r["week"], r["team"]), {})[nfl.norm(r["player"])] = r["offense_snaps"] or 0
    return scores, stats, snaps


def _grade_nfl(con, legs: list) -> int:
    done = 0
    for season in {x["season"] for x in legs}:
        scores, stats, snaps = _nfl_results(season)
        for x in (x for x in legs if x["season"] == season):
            score = scores.get((x["week"], odds.TEAMS[x["home"]], odds.TEAMS[x["away"]]))
            if not score:
                continue
            if not x["player"]:
                result, actual = grade_game_leg(x, *score)
            else:
                stat, who = MARKET_STAT.get(x["market"]), (x["week"], x["team"], nfl.norm(x["player"]))
                played = snaps.get(who[:2])
                if not stat or not x["team"] or not played:
                    continue  # stats not published yet, or a prop we can't grade automatically
                row = stats.get(who)
                if row is None and not played.get(who[2]):
                    if who[2] in played or not any(who[2].split()[-1] in n for n in played):
                        result, actual = "void", None  # did not play
                    else:
                        continue  # maybe a name mismatch, so leave it for a person to check
                else:
                    actual = float((row or {}).get(stat) or 0)
                    result = grade_player_leg(x, actual)
            _set(con, x, result, actual, "nflverse")
            done += 1
    return done


def grade_all() -> dict:
    """Grade everything that can be graded automatically."""
    notes = []
    with closing(connect()) as con, con:
        legs = _open_legs(con)
        done = 0
        football = [x for x in legs if x["sport"] == "nfl"]
        if football:
            done += _grade_nfl(con, football)
        recent = datetime.now(timezone.utc) - timedelta(days=3)
        rest = [x for x in legs if x["sport"] != "nfl" and not x["player"]
                and datetime.fromisoformat(x["kickoff"].replace("Z", "+00:00")) > recent]
        real = {x["sport_key"] for x in rest if not x["paper"]}
        for key in sorted({x["sport_key"] for x in rest}, key=lambda k: (k not in real, k)):
            if key.startswith(("mma_", "boxing_")):
                continue  # no results feed for fights
            try:
                scores = paper.scores(key, [x for x in rest if x["sport_key"] == key], key in real)
            except BetbotError as e:
                notes.append(f"{key}: {e}")
                continue
            for x in (x for x in rest if x["sport_key"] == key and x["event_id"] in scores):
                _set(con, x, *grade_game_leg(x, *scores[x["event_id"]]), "The Odds API")
                done += 1
        _settle_tickets(con)
    return {"graded": done, "notes": notes}


def pending(everything: bool = False) -> list:
    """Finished legs that still need a result looked up. Skips passed-over legs unless asked."""
    with closing(connect()) as con:
        rows = [x for x in _open_legs(con) if everything or x["role"] != "other"]
    seen = {}
    for x in sorted(rows, key=lambda x: x["paper"]):  # a leg on a real ticket counts as real
        seen.setdefault((x["event_id"], x["leg_id"]), x)
    return sorted(seen.values(), key=lambda x: (x["kickoff"], x["game"]))


def settle(entries: list) -> int:
    """Record looked-up results. Each entry needs a source link and one of:

    {"event_id", "home_score", "away_score"}  every winner, spread and total leg in that game
    {"event_id", "winner"}                    the winner market only, such as a fight ("Draw" allowed)
    {"leg_id", "actual"}                      a player's number; the result is worked out from the line
    {"leg_id", "result"}                      won, lost or void, when there is no number
    """
    done = 0
    with closing(connect()) as con, con:
        legs = _open_legs(con)
        for e in entries:
            if not str(e.get("source", "")).startswith("http"):
                raise BetbotError(f"Every result needs a source link: {e}")
            key = "leg_id" if "leg_id" in e else "event_id"
            hits = [x for x in legs if x[key] == e.get(key)]
            if not hits:
                raise BetbotError(f"No finished, ungraded leg matches {e.get(key)}.")
            for x in hits:
                if "home_score" in e and not x["player"]:
                    result, actual = grade_game_leg(x, float(e["home_score"]), float(e["away_score"]))
                elif "winner" in e and x["market"] == "h2h":
                    if e["winner"] not in (x["home"], x["away"], "Draw"):
                        raise BetbotError(f"Winner must be exactly '{x['home']}', '{x['away']}' or 'Draw'.")
                    won = 0 if e["winner"] == "Draw" else 1 if e["winner"] == x["home"] else -1
                    result, actual = grade_game_leg(x, won, 0)[0], None
                elif key == "leg_id" and "actual" in e and x["player"]:
                    actual = float(e["actual"])
                    result = grade_player_leg(x, actual)
                elif key == "leg_id" and e.get("result") in ("won", "lost", "void"):
                    result, actual = e["result"], None
                else:
                    continue
                _set(con, x, result, actual, e["source"])
                done += 1
        _settle_tickets(con)
    return done


def _settle_tickets(con) -> None:
    """One losing leg loses the ticket. Void legs drop out."""
    for t in con.execute("SELECT id FROM tickets WHERE result IS NULL").fetchall():
        got = [r["result"] for r in con.execute(
            "SELECT result FROM legs WHERE ticket_id=? AND role='ticket'", (t["id"],))]
        result = ("lost" if "lost" in got else None if None in got else "won" if "won" in got else "void")
        if result:
            con.execute("UPDATE tickets SET result=? WHERE id=?", (result, t["id"]))


def news(mark: bool = False, practice: bool = False) -> dict:
    """Grade what can be graded, then count what the automatic review hasn't been told about yet.

    Real and paper tickets are counted apart, so paper results never cause a message.
    """
    grade_all()
    with closing(connect()) as con:
        graded = [f"g{r['id']}" for r in con.execute(
            "SELECT l.id FROM legs l JOIN tickets t ON t.id=l.ticket_id"
            " WHERE l.result IS NOT NULL AND l.role != 'other' AND t.paper=?", (int(practice),))]
    waiting = [f"{'q' if practice else 'p'}{x['leg_id']}" for x in pending() if x["paper"] == int(practice)]
    path = db.DATA / "auto.json"
    seen = set(read_json(path, "")["seen"]) if path.exists() else set()
    fresh = {"graded": len(set(graded) - seen), "pending": len(set(waiting) - seen)}
    if mark:
        write_json(path, {"seen": sorted(seen | set(graded) | set(waiting))})
    return fresh


# ---------- report ----------

def _score(legs: list, field: str) -> dict | None:
    """Average promised chance vs what happened, plus Brier score (lower is better)."""
    use = [x for x in legs if x[field] is not None]
    if not use:
        return None
    n, won = len(use), [x["result"] == "won" for x in use]
    return {"n": n, "said": sum(x[field] for x in use) / n, "happened": sum(won) / n,
            "brier": sum((x[field] - w) ** 2 for x, w in zip(use, won)) / n}


def report() -> dict:
    with closing(connect()) as con:
        rows = [dict(r) for r in con.execute(
            "SELECT l.*, t.kind, t.paper FROM legs l JOIN tickets t ON t.id=l.ticket_id WHERE l.result IN ('won','lost')")]
        tickets = [dict(r) for r in con.execute("SELECT * FROM tickets")]
    # The same leg can sit on several tickets. Count it once, keeping the row with Claude's estimate.
    unique = {}
    for x in sorted(rows, key=lambda x: (x["ai_hit"] is None, x["id"])):
        unique.setdefault(x["leg_id"], x)
    legs = list(unique.values())
    bands = [s for s in (_score([x for x in legs if lo <= x["hit"] < hi], "hit") for lo, hi in
             ((0, 0.4), (0.4, 0.5), (0.5, 0.6), (0.6, 0.7), (0.7, 0.8), (0.8, 1.01))) if s]
    judged = [x for x in legs if x["ai_hit"] is not None]
    modeled = [x for x in legs if x["model_hit"] is not None]
    # Paper tickets repeat legs, so each counts once per role.
    rows = list({(x["leg_id"], x["role"], x["kind"]): x for x in sorted(rows, key=lambda x: x["id"])}.values())
    by_role = {role: _score([x for x in rows if x["role"] == role and x["kind"] == kind], "hit")
               for role, kind in (("ticket", "researched"), ("rejected", "researched"))}
    by_role["math_only"] = _score([x for x in rows if x["kind"] == "math_only"], "hit")
    placed = [t for t in tickets if t["status"] == "placed" and (t["result"] or t["cashed_out"])]
    back = sum(t["cashed_out"] or (t["placed_payout"] if t["result"] == "won"
                                   else t["placed_stake"] if t["result"] == "void" else 0) for t in placed)
    return {
        "legs": len(legs), "bands": bands,
        "ai_vs_books": {"books": _score(judged, "hit"), "ai": _score(judged, "ai_hit")},
        "model_vs_books": {"books": _score(modeled, "hit"), "model": _score(modeled, "model_hit")},
        "by_role": by_role,
        "by_sport": {s: _score([x for x in legs if x["sport"] == s], "hit") for s in sorted({x["sport"] for x in legs})},
        "tickets": {name: {"won": sum(t["result"] == "won" for t in group),
                           "settled": sum(t["result"] in ("won", "lost") for t in group)}
                    for name, group in (
                        ("researched", [t for t in tickets if t["kind"] == "researched" and not t["paper"]]),
                        ("paper", [t for t in tickets if t["kind"] == "researched" and t["paper"]]),
                        ("math_only", [t for t in tickets if t["kind"] == "math_only"]))},
        "money": {"tickets": len(placed), "staked": sum(t["placed_stake"] for t in placed), "returned": back},
    }
