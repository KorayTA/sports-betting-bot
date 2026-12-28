"""A small, transparent player projection.

Mean: recency-weighted average of the last 10 games, nudged by the opponent.
Spread: variance grows with the mean; constants were fitted on 2024-25 games.
It is a tie-breaker and a second opinion. The market sets the hit chance.
"""
import math

DECAY, WINDOW, MIN_GAMES = 0.9, 10, 5
# scale: players regress a little from recent form. var: variance per unit of mean.
STATS = {
    "passing_yards": dict(scale=0.972, var=35.4, opp=0.25, use="attempts", min_use=15, min_game=10),
    "rushing_yards": dict(scale=0.989, var=21.7, opp=0.50, use="carries", min_use=6),
    "receiving_yards": dict(scale=0.975, var=20.4, opp=0.25, use="targets", min_use=3),
    "receptions": dict(scale=0.976, var=1.32, opp=0.25, use="targets", min_use=3),
    "touchdowns": dict(scale=0.93, var=1.0, opp=0.0, use=None, min_use=0),
}
MARKET_STAT = {
    "player_pass_yds": "passing_yards", "player_rush_yds": "rushing_yards",
    "player_reception_yds": "receiving_yards", "player_receptions": "receptions",
    "player_anytime_td": "touchdowns",
}


def weighted_mean(recent_first: list) -> float:
    w = [DECAY ** i for i in range(len(recent_first))]
    return sum(a * b for a, b in zip(w, recent_first)) / sum(w)


def project(stat: str, values: list, usage: list, opp_ratio: float = 1.0) -> float | None:
    """values and usage are most recent first. None when there is too little to go on."""
    s = STATS[stat]
    if s.get("min_game"):  # ignore cameo appearances, such as a backup QB's one series
        kept = [(v, u) for v, u in zip(values, usage) if u >= s["min_game"]]
        values, usage = [v for v, _ in kept], [u for _, u in kept]
    values, usage = values[:WINDOW], usage[:WINDOW]
    if len(values) < MIN_GAMES or (s["use"] and weighted_mean(usage) < s["min_use"]):
        return None
    return max(weighted_mean(values) * s["scale"] * (1 + s["opp"] * (opp_ratio - 1)), 0.05)


def gamma_cdf(shape: float, x: float) -> float:
    """Regularised lower incomplete gamma (series below shape+1, continued fraction above)."""
    if x <= 0:
        return 0.0
    front = math.exp(-x + shape * math.log(x) - math.lgamma(shape))
    if x < shape + 1:
        term = total = 1 / shape
        n = shape
        while term > total * 1e-12:
            n += 1
            term *= x / n
            total += term
        return min(1.0, total * front)
    tiny = 1e-300
    b = x + 1 - shape
    c, d = 1 / tiny, 1 / b
    h = d
    for i in range(1, 500):
        an = -i * (i - shape)
        b += 2
        d = an * d + b
        d = 1 / (d if abs(d) > tiny else tiny)
        c = b + an / c
        c = c if abs(c) > tiny else tiny
        h *= d * c
        if abs(d * c - 1) < 1e-12:
            break
    return max(0.0, 1 - front * h)


def spread_of(stat: str, mean: float) -> float:
    return math.sqrt(STATS[stat]["var"] * max(mean, 0.05))


def prob_over(stat: str, mean: float, line: float) -> float:
    if stat == "touchdowns":
        return 1 - math.exp(-mean)
    v = STATS[stat]["var"]  # gamma with mean m and variance v*m: shape m/v, scale v
    return 1 - gamma_cdf(mean / v, line / v)
