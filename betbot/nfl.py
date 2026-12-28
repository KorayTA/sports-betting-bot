"""NFL context from nflverse (stats, injuries, depth charts) plus wind from Open-Meteo."""
import re
import unicodedata
from datetime import datetime, timezone

import requests

from .model import STATS, WINDOW
from .odds import ET, TEAMS, kickoff

SUFFIX = {"jr", "sr", "ii", "iii", "iv", "v"}
# Open-air home stadiums only. Domes and retractable roofs are left out on purpose.
OUTDOOR = {
    "BAL": (39.278, -76.623), "BUF": (42.774, -78.787), "CAR": (35.226, -80.853),
    "CHI": (41.862, -87.617), "CIN": (39.095, -84.516), "CLE": (41.506, -81.700),
    "DEN": (39.744, -105.020), "GB": (44.501, -88.062), "JAX": (30.324, -81.637),
    "KC": (39.049, -94.484), "MIA": (25.958, -80.239), "NE": (42.091, -71.264),
    "NYG": (40.814, -74.074), "NYJ": (40.814, -74.074), "PHI": (39.901, -75.168),
    "PIT": (40.447, -80.016), "SEA": (47.595, -122.332), "SF": (37.403, -121.970),
    "TB": (27.976, -82.503), "TEN": (36.166, -86.771), "WAS": (38.908, -76.864),
}


def norm(name: str) -> str:
    s = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"[.'’]", "", s)
    return " ".join(w for w in re.sub(r"[^a-z ]", " ", s).split() if w not in SUFFIX)


def _load():
    import nflreadpy
    return nflreadpy


def wind(lat: float, lon: float, when: datetime) -> dict | None:
    """Highest wind over the three hours after kickoff."""
    day = when.astimezone(timezone.utc)
    try:
        r = requests.get("https://api.open-meteo.com/v1/forecast", timeout=15, params={
            "latitude": lat, "longitude": lon, "timezone": "UTC", "wind_speed_unit": "mph",
            "temperature_unit": "fahrenheit", "forecast_days": 10,
            "hourly": "temperature_2m,precipitation_probability,wind_speed_10m,wind_gusts_10m"})
        r.raise_for_status()
        h = r.json()["hourly"]
        i = h["time"].index(day.strftime("%Y-%m-%dT%H:00"))
    except (requests.RequestException, KeyError, ValueError):
        return None
    top = lambda k: max((v for v in h[k][i:i + 4] if v is not None), default=0)
    return {"wind_mph": round(top("wind_speed_10m")), "gust_mph": round(top("wind_gusts_10m")),
            "rain_pct": round(top("precipitation_probability")), "temp_f": round(h["temperature_2m"][i] or 0)}


def build(events: list) -> dict:
    """Everything the engine needs to know about the NFL teams playing."""
    import polars as pl
    nfl = _load()
    first = min(kickoff(e) for e in events).astimezone(ET)
    season = first.year if first.month >= 3 else first.year - 1
    playing = {TEAMS[e[k]] for e in events for k in ("home_team", "away_team")}

    sched = {(g["home_team"], g["away_team"]): g for g in
             nfl.load_schedules([season]).sort("gameday").iter_rows(named=True)
             if abs((datetime.fromisoformat(g["gameday"]).date() - first.date()).days) <= 7}
    games = {}
    for e in events:
        h, a = TEAMS[e["home_team"]], TEAMS[e["away_team"]]
        g = sched.get((h, a), {})
        outdoors = h in OUTDOOR and g.get("location", "Home") == "Home"
        games[e["id"]] = {
            "sport": "nfl", "home": h, "away": a, "week": g.get("week"), "home_rest": g.get("home_rest"),
            "away_rest": g.get("away_rest"), "outdoors": outdoors,
            "weather": wind(*OUTDOOR[h], kickoff(e)) if outdoors else None,
        }
    week = max((g["week"] for g in games.values() if g["week"]), default=None)
    # Loaded games can span two NFL weeks, so each team gets the week of its next game.
    team_week = {}
    for e in sorted(events, key=kickoff):
        g = games[e["id"]]
        if g["week"]:
            team_week.setdefault(g["home"], g["week"])
            team_week.setdefault(g["away"], g["week"])

    stats = nfl.load_player_stats([season - 1, season]).with_columns(
        (pl.col("rushing_tds").fill_null(0) + pl.col("receiving_tds").fill_null(0)).alias("touchdowns")
    ).sort("season", "week", descending=True)
    this_year = stats.filter(pl.col("season") == season)

    # How each defense compares with the league average, by position and stat.
    allowed = {}
    for stat in STATS:
        per_game = this_year.group_by("week", "opponent_team", "position_group").agg(pl.col(stat).sum())
        league = dict(per_game.group_by("position_group").agg(pl.col(stat).mean()).rows())
        for team, pos, avg, n in per_game.group_by("opponent_team", "position_group").agg(
                pl.col(stat).mean().alias("avg"), pl.len().alias("n")).rows():
            if n >= 4 and league.get(pos):
                allowed[f"{team}|{pos}|{stat}"] = round(avg / league[pos], 3)

    roster = nfl.load_rosters([season])
    status = {r["gsis_id"]: (r["team"], r["status"]) for r in roster.sort("week").iter_rows(named=True)}

    depth = nfl.load_depth_charts([season]).filter((pl.col("pos_abb") == "QB") & (pl.col("pos_rank") == 1))
    qb1 = {r["team"]: r["player_name"] for r in depth.sort("dt").iter_rows(named=True)}
    last_qb = {}
    for r in this_year.filter(pl.col("attempts") > 0).sort(
            "week", "attempts", descending=True).iter_rows(named=True):
        last_qb.setdefault(r["team"], r["player_display_name"])

    injuries, posted = {}, set()
    try:
        inj = nfl.load_injuries([season])
        for r in inj.filter(pl.col("week").is_in(list(team_week.values()))).iter_rows(named=True):
            if r["week"] != team_week.get(r["team"]):
                continue
            posted.add(r["week"])
            if (r["report_status"] or "Did Not" in (r["practice_status"] or "")):
                injuries[f"{norm(r['full_name'])}|{r['team']}"] = {
                    "name": r["full_name"], "team": r["team"], "pos": r["position"],
                    "status": r["report_status"], "practice": r["practice_status"],
                    "injury": r["report_primary_injury"] or r["practice_primary_injury"]}
    except Exception:  # the injury file can lag at the start of a week
        pass

    missing = sorted(set(team_week.values()) - posted)
    report = "current" if posted and not missing else \
        f"not posted yet for week {', '.join(map(str, missing)) or week}"

    use = {k: s["use"] for k, s in STATS.items()}
    players = {}
    for r in stats.iter_rows(named=True):
        pid = r["player_id"]
        team, state = status.get(pid, (r["team"], None))
        if team not in playing or r["position_group"] not in ("QB", "RB", "WR", "TE"):
            continue
        p = players.setdefault(pid, {
            "name": r["player_display_name"], "team": team, "pos": r["position_group"],
            "roster": state, "weeks": [], "changed_team": False,
            "stats": {k: [] for k in STATS}, "use": {k: [] for k in STATS}})
        if len(p["weeks"]) >= WINDOW + 4:  # spare games in case some are cameos
            continue
        p["weeks"].append(f"{r['season']}w{r['week']}")
        p["changed_team"] |= r["team"] != team
        for k in STATS:
            p["stats"][k].append(r[k] or 0)
            p["use"][k].append((r[use[k]] or 0) if use[k] else 0)

    by_name = {}
    for p in players.values():
        by_name.setdefault(norm(p["name"]), []).append(p)

    return {
        "season": season, "week": week, "stats_through": f"{season} week {this_year['week'].max()}",
        "injury_report": report,
        "games": games, "allowed": allowed, "players": by_name, "injuries": injuries,
        "qb_change": {t: {"now": qb1[t], "last_game": last_qb[t]} for t in playing
                      if t in qb1 and t in last_qb and norm(qb1[t]) != norm(last_qb[t])},
    }
