"""Background for each game. The NFL gets stats, injuries and weather; other sports rely on odds plus research."""
from datetime import datetime, timezone

from . import nfl
from .settings import DATA, read_json, write_json

CONTEXT = DATA / "context.json"
EMPTY = {"season": None, "week": None, "stats_through": None, "injury_report": None, "games": {},
         "allowed": {}, "players": {}, "injuries": {}, "qb_change": {}}


def build(events: list) -> dict:
    football = [e for e in events if e["sport"] == "nfl"]
    ctx = nfl.build(football) if football else {k: (dict(v) if isinstance(v, dict) else v) for k, v in EMPTY.items()}
    for e in events:
        if e["sport"] != "nfl":
            ctx["games"][e["id"]] = {"sport": e["sport"], "home": e["home_team"], "away": e["away_team"],
                                     "weather": None, "outdoors": False}
    ctx["built_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    write_json(CONTEXT, ctx)
    return ctx


def load() -> dict:
    return read_json(CONTEXT, "No game info loaded yet. Run refresh first.")
