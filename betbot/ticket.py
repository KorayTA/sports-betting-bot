"""Choose the best set of legs for a leg count, a target payout, or both."""
import math
from datetime import datetime, timedelta

from .pricing import american, from_american
from .settings import BetbotError

STEP = 0.02          # payout resolution on a log scale
PER_GAME_POOL = 60   # best legs per game that the search looks at
MAX_GAMES = 30       # on huge slates, such as college basketball, search only the best games


def _conflict(a: dict, b: dict) -> bool:
    """Two legs in one game may not share a player or both sit on the team result/total."""
    if a["player"] and b["player"]:
        return a["player"] == b["player"]
    return not a["player"] and not b["player"]


def _options(legs: list, forced: list, per_game: int) -> list:
    """Every allowed way to use one game: skip it, one leg, or two."""
    if len(forced) >= per_game:
        return [tuple(forced)]
    singles = [(x,) for x in legs]
    if forced:
        base = tuple(forced)
        return [base] + [base + s for s in singles if not any(_conflict(s[0], f) for f in base)]
    opts = [()] + singles
    if per_game >= 2:
        top = legs[:20]
        opts += [(a, b) for i, a in enumerate(top) for b in top[i + 1:] if not _conflict(a, b)]
    return opts


def build(legs: list, cfg: dict, n: int | None = None, payout: float | None = None, stake: float = 10,
          style: str | None = None, include=(), per_game: int | None = None) -> list:
    if not n and not payout:
        raise BetbotError("Say how many legs, a target payout, or both.")
    if payout and payout <= stake:
        raise BetbotError("The target payout has to be more than the stake.")
    per_game = per_game or cfg["max_legs_per_game"]
    forced = []
    for i in include:
        hit = next((x for x in legs if x["id"] == i), None)
        if not hit:
            raise BetbotError(f"Leg {i} isn't in the current odds. Run legs again to get fresh ids.")
        if hit not in forced:
            forced.append(hit)
    for i, a in enumerate(forced):
        for b in forced[i + 1:]:
            if a["event_id"] == b["event_id"] and a["player"] == b["player"] and a["market"] == b["market"]:
                raise BetbotError(f"These two can't go together: {a['pick']} / {b['pick']}.")
    if n and len(forced) > n:
        raise BetbotError(f"You picked {len(forced)} legs but asked for a {n}-leg ticket.")

    band = cfg["price_bands"][style or ("any" if payout else "balanced")]
    lo, hi = from_american(band[0]), from_american(band[1])
    games = {}
    for x in legs:
        g = games.setdefault(x["event_id"], {"legs": [], "forced": []})
        if x in forced:
            g["forced"].append(x)
        elif lo - 1e-9 <= x["price"] <= hi + 1e-9:
            g["legs"].append(x)
    games = {k: g for k, g in games.items() if g["legs"] or g["forced"]}
    if len(games) > MAX_GAMES:
        rank = sorted(games, key=lambda k: (not games[k]["forced"], -max(
            (x["score"] for x in games[k]["legs"]), default=0)))
        games = {k: games[k] for k in rank[:MAX_GAMES]}
    most = sum(max(per_game, len(g["forced"])) for g in games.values())
    if n and n > most:
        raise BetbotError(
            f"Only {most} legs are possible with {len(games)} games at {per_game} per game. "
            "Ask for fewer legs, add days, or allow two legs per game.")
    goal = math.log(payout / stake) if payout else None
    most_n = n or min(12, max(most, len(forced)))

    # best[(legs used, payout bucket)] = (score, picks). One pass per game.
    best = {(0, 0): (0.0, ())}
    for g in games.values():
        pool = g["legs"]
        if goal is not None:
            # Keep good legs across the whole price range, not just the top scorers.
            seen, spread = {}, []
            for x in pool:
                b = round(math.log(x["price"]) / 0.05)
                if seen.get(b, 0) < 4:
                    seen[b] = seen.get(b, 0) + 1
                    spread.append(x)
            pool = spread
        opts = _options(pool[:PER_GAME_POOL], g["forced"], max(per_game, len(g["forced"])))
        nxt = {}
        for (k, b), (s, picks) in best.items():
            for o in opts:
                k2 = k + len(o)
                if k2 > most_n:
                    continue
                b2 = b + round(sum(math.log(x["price"]) for x in o) / STEP) if goal is not None else 0
                if goal is not None and b2 * STEP > goal + 0.35:
                    continue
                s2 = s + sum(x["score"] for x in o)
                if (k2, b2) not in nxt or s2 > nxt[k2, b2][0]:
                    nxt[k2, b2] = (s2, picks + o)
        best = nxt
    done = [(s, b, p) for (k, b), (s, p) in best.items() if p and (k == n if n else k >= min(2, most))]
    if not done:
        raise BetbotError("No ticket fits that request. Try a different leg count, payout or style.")
    if goal is None:
        picks = max(done, key=lambda t: t[0])[2]
    else:
        miss = lambda t: abs(sum(math.log(x["price"]) for x in t[2]) - goal)
        near = [t for t in done if miss(t) <= 0.10]
        picks = max(near, key=lambda t: t[0])[2] if near else min(done, key=miss)[2]
    return sorted(picks, key=lambda x: (x["kickoff"], -x["hit"]))


def summary(picks: list, stake: float) -> dict:
    price = math.prod(x["price"] for x in picks)
    hit = math.prod(x["hit"] for x in picks)
    windows, run, opened = [], 1.0, None
    for x in picks:  # sorted by start time; starts within an hour count as one window
        start = datetime.fromisoformat(x["kickoff"].replace("Z", "+00:00"))
        if opened is None or start - opened > timedelta(hours=1):
            opened = start
            windows.append({"kickoff_et": x["kickoff_et"], "legs": 0})
        run *= x["hit"]
        windows[-1]["legs"] += 1
        windows[-1]["alive_after"] = run
    ids = [x["event_id"] for x in picks]
    return {
        "legs": len(picks), "stake": stake, "payout": round(stake * price, 2), "american": american(price),
        "hit": hit, "one_in": round(1 / hit, 1), "avg_loss": round(stake * (1 - hit * price), 2),
        "windows": windows, "same_game": len(ids) != len(set(ids)),
    }
