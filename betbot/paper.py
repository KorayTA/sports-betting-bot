"""Daily practice tickets nobody bets, and the odds-credit budget that keeps them cheap."""
from datetime import datetime, timedelta, timezone

from . import context, db, odds
from .settings import BetbotError, config, read_json, write_json

SCORES_COST = 2


def folder():
    return db.DATA / "paper"


def today():
    return odds.bet_date(datetime.now(timezone.utc))


def spent_today() -> int:
    path = db.DATA / "paper_credits.json"
    log = read_json(path, "") if path.exists() else {}
    return log.get(today().isoformat(), 0)


def spend(credits: int) -> None:
    path = db.DATA / "paper_credits.json"
    log = read_json(path, "") if path.exists() else {}
    log[today().isoformat()] = log.get(today().isoformat(), 0) + credits
    write_json(path, log)


def room() -> int:
    """Credits paper work may still use today, without touching the reserve kept for real requests."""
    cfg = config()["paper"]
    left = odds.credits_left()
    if left is None:
        return 0
    return max(0, min(cfg["daily_credits"] - spent_today(), left - cfg["reserve"]))


def scores(sport_key: str, legs: list, real: bool) -> dict:
    """Final scores, reused when already fetched. Only paper-only lookups can be refused for budget."""
    path = db.DATA / "scores.json"
    cache = read_json(path, "") if path.exists() else {}
    hit = cache.get(sport_key)
    if hit:
        at = datetime.fromisoformat(hit["at"])
        age = datetime.now(timezone.utc) - at
        newest = max(datetime.fromisoformat(x["kickoff"].replace("Z", "+00:00")) for x in legs)
        complete = all(x["event_id"] in hit["scores"] for x in legs)
        if at > newest and age < timedelta(hours=6) and (complete or age < timedelta(hours=1)):
            return hit["scores"]
    if not real and room() < SCORES_COST:
        raise BetbotError("paper-only scores skipped to stay inside the credit budget")
    found = odds.final_scores(sport_key)
    spend(SCORES_COST)
    cache[sport_key] = {"at": db.now(), "scores": found}
    write_json(path, cache)
    return found


def _choose(found: dict, budget: int, day: int) -> tuple:
    """(events, {event id: prop markets}, cost). Even days cover two sports; odd days one sport plus props."""
    wanted = 2 if day % 2 == 0 else 1
    names = sorted(found)
    start = (day // 2) % len(names)
    names = names[start:] + names[:start]
    if wanted == 1:
        names.sort(key=lambda n: not odds.sport(n)["props"])  # stable, so the rotation holds
    chosen, cost = [], 0
    for name in names:
        price = len(odds.sport(name)["main"])
        if len(chosen) < wanted and cost + price <= budget:
            chosen.append(name)
            cost += price
    events = [e for n in chosen for e in found[n]]
    props = {}
    for name in chosen:
        markets = odds.sport(name)["props"]
        extra = min(budget - cost, len(markets))
        if extra < 1:
            continue
        plain = [m for m in markets if "alternate" not in m] or markets
        shift = day % len(plain)
        order = plain[shift:] + plain[:shift] + [m for m in markets if m not in plain]
        game = found[name][day % len(found[name])]
        props[game["id"]] = order[:extra]
        cost += extra
    return events, props, cost


def pull() -> dict:
    """Today's paper odds, pulled at most once a day. The caller points the odds files at the paper folder."""
    if odds.SNAPSHOT.exists():
        snap = odds.latest()
        if odds.bet_date(datetime.fromisoformat(snap["fetched_at"])) == today():
            return snap
    budget = room()
    if budget < 2:
        raise BetbotError("No credits for paper tickets today (daily budget used, or reserve reached).")
    found = {}
    for name in odds.check():
        try:
            games = odds.upcoming(name, "today")
        except odds.Refused:
            continue
        if games:
            found[name] = games
    if not found:
        raise BetbotError("No games left today.")
    events, props, cost = _choose(found, budget, today().toordinal())
    if not events:
        raise BetbotError("Not enough credits for any sport playing today.")
    spend(cost)  # charged up front, so a failed pull can't be retried past the budget
    snap = odds.refresh(events, False, props)
    context.build(snap["events"])
    return snap
