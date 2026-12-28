"""Made-up odds in The Odds API's response format, for tests only. Never use these to bet."""
import random

BOOKS = ["fanduel", "draftkings", "betmgm", "caesars", "betrivers", "espnbet"]


def two_way(rng, p, hold=0.045):
    p = min(max(p + rng.gauss(0, 0.008), 0.03), 0.97)
    return [round(max(1.01, 1 / (q * (1 + hold))), 3) for q in (p, 1 - p)]


def event(eid, home, away, start, spread=-3.0, total=44.5, props=(), seed=1, sport="nfl", key="americanfootball_nfl"):
    """props: [(player, market, line, over_prob)]"""
    from statistics import NormalDist
    rng = random.Random(f"{seed}{eid}")
    books = []
    for b in BOOKS:
        pw = NormalDist(-spread, 13).cdf(0)
        h = two_way(rng, 1 - pw)
        mk = [{"key": "h2h", "outcomes": [{"name": home, "price": h[0]}, {"name": away, "price": h[1]}]}]
        for key, pts in (("spreads", [spread]), ("alternate_spreads", [spread + d for d in (-6, -3, 3, 6, 9)])):
            out = []
            for pt in pts:
                a = two_way(rng, 1 - NormalDist(-spread, 13).cdf(-pt))
                out += [{"name": home, "price": a[0], "point": pt}, {"name": away, "price": a[1], "point": -pt}]
            mk.append({"key": key, "outcomes": out})
        a = two_way(rng, 0.5)
        mk.append({"key": "totals", "outcomes": [{"name": "Over", "price": a[0], "point": total},
                                                 {"name": "Under", "price": a[1], "point": total}]})
        for player, market, line, p in props:
            if market == "player_anytime_td":
                mk.append({"key": market, "outcomes": [
                    {"name": "Yes", "description": player, "price": round(1 / (p * 1.18), 3)}]})
                continue
            a = two_way(rng, p)
            mk.append({"key": market, "outcomes": [
                {"name": s, "description": player, "price": x, "point": line} for s, x in zip(("Over", "Under"), a)]})
        books.append({"key": b, "title": b, "markets": mk})
    return {"id": eid, "sport": sport, "sport_key": key, "home_team": home, "away_team": away, "commence_time": start, "bookmakers": books}


def winner_only(eid, sides, probs, start, sport, key, seed=1):
    """Fights (two outcomes) and soccer (three, with a Draw). sides = (home, away[, "Draw"])."""
    rng = random.Random(f"{seed}{eid}")
    books = []
    for b in BOOKS:
        out = [{"name": s, "price": round(1 / (max(0.02, p + rng.gauss(0, 0.005)) * 1.05), 3)} for s, p in zip(sides, probs)]
        books.append({"key": b, "title": b, "markets": [{"key": "h2h", "outcomes": out}]})
    return {"id": eid, "sport": sport, "sport_key": key, "home_team": sides[0], "away_team": sides[1],
            "commence_time": start, "bookmakers": books}
