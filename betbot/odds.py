"""The Odds API client. The key goes in a header so it never lands in a URL or an error."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

from .settings import DATA, BetbotError, api_key, config, read_json, write_json

BASE = "https://api.the-odds-api.com/v4/sports"
ET = ZoneInfo("America/New_York")
DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
SNAPSHOT = DATA / "odds_latest.json"

TEAMS = {
    "Arizona Cardinals": "ARI", "Atlanta Falcons": "ATL", "Baltimore Ravens": "BAL",
    "Buffalo Bills": "BUF", "Carolina Panthers": "CAR", "Chicago Bears": "CHI",
    "Cincinnati Bengals": "CIN", "Cleveland Browns": "CLE", "Dallas Cowboys": "DAL",
    "Denver Broncos": "DEN", "Detroit Lions": "DET", "Green Bay Packers": "GB",
    "Houston Texans": "HOU", "Indianapolis Colts": "IND", "Jacksonville Jaguars": "JAX",
    "Kansas City Chiefs": "KC", "Las Vegas Raiders": "LV", "Los Angeles Chargers": "LAC",
    "Los Angeles Rams": "LA", "Miami Dolphins": "MIA", "Minnesota Vikings": "MIN",
    "New England Patriots": "NE", "New Orleans Saints": "NO", "New York Giants": "NYG",
    "New York Jets": "NYJ", "Philadelphia Eagles": "PHI", "Pittsburgh Steelers": "PIT",
    "San Francisco 49ers": "SF", "Seattle Seahawks": "SEA", "Tampa Bay Buccaneers": "TB",
    "Tennessee Titans": "TEN", "Washington Commanders": "WAS",
}


def kickoff(event: dict) -> datetime:
    return datetime.fromisoformat(event["commence_time"].replace("Z", "+00:00"))


def sport(name: str) -> dict:
    """Settings for a sport nickname, or for a raw Odds API key such as tennis_atp_us_open."""
    known = config()["sports"]
    name = name.strip().lower()
    if name in known:
        return {"name": name, **known[name]}
    for nick, s in known.items():
        if s["key"] == name:
            return {"name": nick, **s}
    if "_" in name:
        return {"name": name, "key": name, "main": ["h2h", "spreads", "totals"], "props": []}
    raise BetbotError(f"Unknown sport '{name}'. Known: {', '.join(known)}, or an Odds API key like tennis_atp_us_open.")


def bet_date(when: datetime):
    """The ET date a game belongs to. A UFC main event at 12:30 AM still counts as Saturday night."""
    return (when.astimezone(ET) - timedelta(hours=4)).date()


def pick_events(events: list, days: str = "all", now: datetime | None = None, games: list | None = None) -> list:
    """Not started, inside the next 7 days, on the requested days and matching any team or fighter given."""
    now = now or datetime.now(timezone.utc)
    today = bet_date(now)
    window = [today + timedelta(days=i) for i in range(7)]
    dates = set()
    for d in (x.strip().lower() for x in days.split(",")):
        if d == "all":
            dates |= set(window)
        elif d in ("today", "tonight"):
            dates.add(today)
        elif d == "tomorrow":
            dates.add(window[1])
        elif d in DAYS:
            dates |= {x for x in window if DAYS[x.weekday()] == d}
        else:
            raise BetbotError(f"Unknown day '{d}'. Use today, tomorrow, weekday names like friday,saturday, or all.")
    want = [g.lower() for g in games or []]
    return sorted(
        (e for e in events if kickoff(e) > now and bet_date(kickoff(e)) in dates
         and (not want or any(g in f"{e['home_team']} {e['away_team']}".lower() for g in want))),
        key=lambda e: (e["commence_time"], e["id"]))


class Refused(BetbotError):
    """The API did not accept a parameter, such as a market it doesn't offer for this sport."""


KEY_PROBLEMS = {
    "MISSING_KEY": "The key didn't reach The Odds API. Check that .env has ODDS_API_KEY=yourkey on one line.",
    "INVALID_KEY": "The Odds API doesn't recognize this key. Copy it again from the email, with no spaces.",
    "DEACTIVATED_KEY": "This key has been turned off. Get a new one at the-odds-api.com.",
    "OUT_OF_USAGE_CREDITS": "This month's odds credits are used up. They reset monthly, or you can upgrade.",
    "EXCEEDED_FREQ_LIMIT": "Too many requests at once. Wait a few seconds and retry.",
}


def _error_code(r) -> str:
    try:
        return str(r.json().get("error_code") or "")
    except (ValueError, AttributeError):
        return ""


def _get(path: str, **params):
    key = api_key()
    try:
        r = requests.get(BASE + path, params=params, headers={"x-api-key": key}, timeout=30)
    except requests.exceptions.SSLError:
        raise BetbotError("Secure connection to The Odds API failed. Antivirus or a VPN may be intercepting it. "
                          "Don't turn off certificate checks.") from None
    except requests.RequestException as e:
        raise BetbotError(f"Could not reach The Odds API ({type(e).__name__}). Check your internet and "
                          "https://status.the-odds-api.com") from None
    if r.ok:
        return r.json(), r.headers.get("x-requests-remaining")
    code = _error_code(r)
    tag = f" [{code or 'no code'}, HTTP {r.status_code}]"
    if code in KEY_PROBLEMS:
        raise BetbotError(KEY_PROBLEMS[code] + tag)
    if r.status_code == 429:
        raise BetbotError(KEY_PROBLEMS["EXCEEDED_FREQ_LIMIT"] + tag)
    if r.status_code in (404, 422):
        raise Refused("The Odds API doesn't offer that sport, game or market right now." + tag)
    if r.status_code == 401:
        raise BetbotError("The Odds API refused the key." + tag)
    raise BetbotError("The Odds API had a problem. Check https://status.the-odds-api.com" + tag)


def check() -> list:
    """Prove the key works. Listing sports costs no credits. Returns our sports that are in season."""
    rows, _ = _get("/")
    active = {r["key"] for r in rows if r.get("active", True)}
    return [name for name, s in config()["sports"].items() if s["key"] in active]


def upcoming(name: str, days: str, games: list | None = None) -> list:
    """Free: lists games without odds."""
    s = sport(name)
    events, _ = _get(f"/{s['key']}/events")
    return [{**e, "sport": s["name"], "sport_key": s["key"]} for e in pick_events(events, days, games=games)]


def cost_of(events: list, quick: bool) -> int:
    regions = len(config()["region"].split(","))
    names = {e["sport"] for e in events}
    cost = sum(len(sport(n)["main"]) for n in names)
    if not quick:
        cost += sum(len(sport(e["sport"])["props"]) for e in events)
    return cost * regions


def plan(sports: list, days: str, quick: bool, games: list | None = None):
    """Which games, the most this refresh can cost, and which sports have nothing on."""
    chosen, empty = [], []
    for name in dict.fromkeys(sports):
        try:
            found = upcoming(name, days, games)
        except Refused:
            found = []
        chosen += found
        if not found:
            empty.append(name)
    if not chosen:
        raise BetbotError(f"Nothing found for {', '.join(sports)} on '{days}' in the next 7 days.")
    return chosen, cost_of(chosen, quick), empty


def credits_left() -> int | None:
    """Free: the sports list costs nothing but still reports the balance."""
    _, left = _get("/")
    return None if left is None else int(float(left))


def refresh(chosen: list, quick: bool, props: dict | None = None) -> dict:
    """props limits which games get extra markets: {event id: [market, ...]}."""
    common = {"regions": config()["region"], "oddsFormat": "decimal"}
    events = {e["id"]: {**e, "bookmakers": []} for e in chosen}
    failed, left = [], None
    for name in dict.fromkeys(e["sport"] for e in chosen):
        s = sport(name)
        try:
            try:
                main, rem = _get(f"/{s['key']}/odds", markets=",".join(s["main"]), **common)
            except Refused:  # some sports only offer the winner market
                main, rem = _get(f"/{s['key']}/odds", markets="h2h", **common)
        except BetbotError as err:
            failed.append(f"{name}: {err}")
            continue
        left = rem or left
        for e in main:
            if e["id"] in events:
                events[e["id"]]["bookmakers"] += e.get("bookmakers", [])
    if not quick:
        for e in chosen:
            s = sport(e["sport"])
            markets = s["props"] if props is None else props.get(e["id"])
            if not markets:
                continue
            try:
                extra, rem = _get(f"/{s['key']}/events/{e['id']}/odds", markets=",".join(markets), **common)
            except BetbotError as err:
                failed.append(f"{e['away_team']} vs {e['home_team']} props: {err}")
                continue
            left = rem or left
            events[e["id"]]["bookmakers"] += extra.get("bookmakers", [])
    if not any(e["bookmakers"] for e in events.values()):
        raise BetbotError("No odds came back. " + (failed[0] if failed else "Books may not have posted lines yet."))
    snap = {
        "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "quick": quick, "credits_left": left, "failed": failed, "events": list(events.values()),
    }
    write_json(SNAPSHOT, snap)
    write_json(DATA / "odds_history" / f"{snap['fetched_at'].replace(':', '')}.json", snap)
    return snap


def final_scores(sport_key: str) -> dict:
    """{event id: (home score, away score)} for games finished in the last 3 days. Costs 2 credits."""
    rows, _ = _get(f"/{sport_key}/scores", daysFrom=3)
    out = {}
    for g in rows:
        got = {s["name"]: s["score"] for s in g.get("scores") or []}
        if g.get("completed") and g["home_team"] in got and g["away_team"] in got:
            out[g["id"]] = (float(got[g["home_team"]]), float(got[g["away_team"]]))
    return out


def latest() -> dict:
    return read_json(SNAPSHOT, "No odds pulled yet. Run refresh first.")


def age_hours(snap: dict) -> float:
    return (datetime.now(timezone.utc) - datetime.fromisoformat(snap["fetched_at"])).total_seconds() / 3600
