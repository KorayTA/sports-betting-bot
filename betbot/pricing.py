"""Turn many books' odds into candidate legs with a fair hit chance and a cutoff."""
import hashlib
import math
import re
from statistics import NormalDist, median

from . import model
from .nfl import norm
from .odds import ET, TEAMS, kickoff

LABEL = {
    "player_pass_yds": "passing yards", "player_rush_yds": "rushing yards",
    "player_reception_yds": "receiving yards", "player_anytime_td": "anytime TD",
    "player_goal_scorer_anytime": "anytime goal", "player_threes": "made threes",
    "player_points_rebounds_assists": "points + rebounds + assists",
    "batter_home_runs": "home runs",
}
FIGHTS = {"ufc", "boxing"}
# Typical final-margin and total swings, used only to decide how far a line can move before it's a pass.
GAME_SD = {"nfl": 13, "ncaaf": 16, "nba": 13, "ncaab": 11, "wnba": 12, "nhl": 2.4, "mlb": 4.4}
PROP_VAR = {"player_points": 2.5, "player_points_rebounds_assists": 2.3}  # variance per unit of the line
PLUS_LINE = {"spreads"}  # a bigger number is better for the bettor
PASSING = {"player_pass_yds", "player_reception_yds", "player_receptions"}


def american(d: float) -> str:
    return f"+{round((d - 1) * 100)}" if d >= 2 else f"-{round(100 / (d - 1))}"


def from_american(a: float) -> float:
    return 1 + a / 100 if a > 0 else 1 + 100 / -a


def label(market: str) -> str:
    return LABEL.get(market) or re.sub("^(player|batter|pitcher)_", "", market).replace("_", " ")


def base_market(key: str) -> str:
    return key.removeprefix("alternate_").removesuffix("_alternate")


def _collect(event: dict) -> dict:
    """{(market, player, side, point): {book: decimal price}}; alternates fold into the main market."""
    out = {}
    for b in event.get("bookmakers", []):
        for m in b.get("markets", []):
            market = base_market(m["key"])
            if market.endswith("_lay"):  # exchange lay prices are not bets we can place
                continue
            for o in m.get("outcomes", []):
                if not o.get("price") or o["price"] <= 1:
                    continue
                sel = (market, o.get("description", ""), o["name"], o.get("point"))
                out.setdefault(sel, {}).setdefault(b["key"], o["price"])
    return out


def _opposite(sel: tuple, event: dict) -> tuple | None:
    market, player, side, point = sel
    if market == "spreads":
        other = event["home_team"] if side == event["away_team"] else event["away_team"]
        return market, player, other, (-point if point is not None else None)
    flip = {"Over": "Under", "Under": "Over", "Yes": "No"}.get(side)
    return (market, player, flip, point) if flip else None


def _fair(prices: dict, against: dict, margin: float) -> tuple:
    """(hit chance, how, disagreement between books). Two-sided odds let us remove the margin exactly."""
    ps = []
    for book in prices.keys() & against.keys():
        a, b = 1 / prices[book], 1 / against[book]
        if 0.99 <= a + b <= 1.18:  # outside this the two prices are stale or mismatched
            ps.append(a / (a + b))
    if len(ps) >= 2:
        return median(ps), "two-sided", max(ps) - min(ps)
    ps = [1 / d / (1 + margin) for d in prices.values()]
    return median(ps), "estimated", max(ps) - min(ps)


def _fair_winner(sel: tuple, sels: dict, margin: float) -> tuple:
    """Winner markets can have two or three outcomes (soccer draws), so use each book's full set."""
    rows = {s: p for s, p in sels.items() if s[0] == "h2h"}
    outcomes = max(sum(book in p for p in rows.values()) for book in rows[sel])
    ps = []
    for book, price in rows[sel].items():
        implied = [1 / p[book] for p in rows.values() if book in p]
        if len(implied) == outcomes >= 2 and 0.99 <= sum(implied) <= 1.18:
            ps.append(1 / price / sum(implied))
    if len(ps) >= 2:
        return median(ps), "two-sided", max(ps) - min(ps)
    return _fair(rows[sel], {}, margin)


def _line_cutoff(sport: str, market: str, side: str, point: float | None, p: float) -> float | None:
    """The worst line still worth taking: about 3 points of hit chance worse than quoted."""
    if point is None or market == "h2h":
        return None
    if market in ("spreads", "totals"):
        sd = GAME_SD.get(sport, 0)  # unknown sport: accept no worse line
    elif sport == "nfl" and market in model.MARKET_STAT:
        sd = model.spread_of(model.MARKET_STAT[market], point)
    else:
        sd = math.sqrt(PROP_VAR.get(market, 1.2) * max(point, 0.5))
    z = NormalDist().inv_cdf(min(max(p, 0.02), 0.98))
    give = math.floor(2 * 0.03 * sd / NormalDist().pdf(z)) / 2
    return point - give if side == "Under" or market in PLUS_LINE else point + give


def _player(ctx: dict, name: str, teams: set) -> dict | None:
    found = [p for p in ctx["players"].get(norm(name), []) if p["team"] in teams]
    return found[0] if len(found) == 1 else None


def _model_prob(ctx, player, market, side, point, opponent):
    stat = model.MARKET_STAT.get(market)
    if not stat or not player or player["changed_team"]:
        return None, None
    ratio = ctx["allowed"].get(f"{opponent}|{player['pos']}|{stat}", 1.0)
    mean = model.project(stat, player["stats"][stat], player["use"][stat], ratio)
    if mean is None:
        return None, None
    over = model.prob_over(stat, mean, point or 0.5)
    return (1 - over if side == "Under" else over), mean


def _describe(sport, market, player, side, point):
    if market == "h2h":
        return "Draw" if side == "Draw" else f"{side} to win"
    if market == "spreads":
        return f"{side} {point:+g}" if point else f"{side} pick'em"
    if market == "totals":
        unit = "rounds" if sport in FIGHTS else {"nhl": "goals", "mlb": "runs"}.get(
            sport, "goals" if sport in ("epl", "ucl", "mls") or sport.startswith("soccer") else "points")
        return f"{side} {point:g} total {unit}"
    if side == "Yes" or point is None:
        return f"{player} {label(market)}"
    return f"{player} {side.lower()} {point:g} {label(market)}"


def matchup(g: dict) -> str:
    neutral = g["sport"] in FIGHTS or g["sport"].startswith("tennis")
    return f"{g['away']} {'vs' if neutral else 'at'} {g['home']}"


def candidates(snap: dict, ctx: dict, cfg: dict) -> list:
    legs = []
    for e in snap["events"]:
        g = ctx["games"].get(e["id"])
        if not g:
            continue
        sport = g["sport"]
        nfl_game = sport == "nfl"
        sels = _collect(e)
        for sel, prices in sels.items():
            market, who, side, point = sel
            if side == "No" or len(prices) < cfg["min_books"]:
                continue
            margin = cfg["one_sided_margin"].get(market, cfg["one_sided_margin"]["default"])
            if market == "h2h":
                p, how, disagree = _fair_winner(sel, sels, margin)
            else:
                p, how, disagree = _fair(prices, sels.get(_opposite(sel, e), {}), margin)
            price = median(prices.values())
            flags, player, team, opp = [], None, None, None
            if nfl_game and who:
                player = _player(ctx, who, {g["home"], g["away"]})
                if player:
                    team = player["team"]
                    opp = g["home"] if team == g["away"] else g["away"]
                    if player["roster"] not in ("ACT", "INA", None):
                        continue  # injured reserve, cut, suspended
                    inj = ctx["injuries"].get(f"{norm(who)}|{team}")
                    if inj and inj["status"] in ("Out", "Doubtful"):
                        continue
                    if inj:
                        flags.append(f"{inj['status'] or 'Missed practice'} ({inj['injury'] or 'injury'})")
                    if player["changed_team"]:
                        flags.append("changed teams recently")
                else:
                    flags.append("no stats match")
            elif market in ("h2h", "spreads") and side != "Draw":
                team = TEAMS[side] if nfl_game else side
            if team in ctx["qb_change"] and side != "Under":
                q = ctx["qb_change"][team]
                flags.append(f"QB change: {q['now']} listed, {q['last_game']} played last")
            w = g["weather"]
            if w and w["wind_mph"] >= 15 and side == "Over" and (market in PASSING or market == "totals"):
                flags.append(f"wind {w['wind_mph']} mph")
            mp, mean = _model_prob(ctx, player, market, side, point, opp) if nfl_game else (None, None)
            stat = model.MARKET_STAT.get(market)
            # A big gap usually means the model is missing news, so it earns no credit.
            gap = mp - p if mp is not None else 0.0
            lean = max(-0.10, min(0.10, gap)) if abs(gap) <= 0.15 else 0.0
            score = (math.log(p * price) + cfg["model_weight"] * lean
                     - 0.04 * len(flags) - 0.10 * min(disagree, 0.2))
            raw = "|".join(map(str, (e["id"], *sel)))
            legs.append({
                "id": hashlib.sha1(raw.encode()).hexdigest()[:6], "event_id": e["id"],
                "sport": sport, "sport_key": e["sport_key"], "home": e["home_team"], "away": e["away_team"],
                "season": ctx["season"] if nfl_game else None, "week": g.get("week"),
                "game": matchup(g), "kickoff": e["commence_time"],
                "kickoff_et": kickoff(e).astimezone(ET).strftime("%a %I:%M %p").replace(" 0", " "),
                "market": market, "player": who or None, "team": team, "side": side, "point": point,
                "pick": _describe(sport, market, who, side, point), "price": round(price, 4),
                "american": american(price), "books": len(prices), "hit": round(p, 4), "method": how,
                "disagree": round(disagree, 3), "model_hit": round(mp, 4) if mp is not None else None,
                "projection": round(mean, 1) if mean is not None else None,
                "last5": player["stats"][stat][:5] if player and stat else None,
                "worst_price": american(max(1.01, price * 0.96)),
                "worst_line": _line_cutoff(sport, market, side, point, p), "flags": flags, "score": round(score, 5),
            })
    return sorted(legs, key=lambda x: -x["score"])
