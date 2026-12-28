"""SQLite log: tickets, the legs on them, the legs rejected or passed over, and how they turned out."""
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone

from . import odds
from .settings import DATA, BetbotError

SCHEMA = """
CREATE TABLE IF NOT EXISTS tickets (
  id INTEGER PRIMARY KEY, created_at TEXT NOT NULL, odds_at TEXT, sports TEXT,
  kind TEXT NOT NULL DEFAULT 'researched' CHECK (kind IN ('researched','math_only')),
  pair_id INT REFERENCES tickets(id),
  status TEXT NOT NULL DEFAULT 'recommended' CHECK (status IN ('recommended','placed','passed')),
  request TEXT, idea TEXT, summary TEXT, stake REAL, est_payout REAL, hit REAL,
  placed_at TEXT, placed_stake REAL, placed_payout REAL,
  result TEXT CHECK (result IN ('won','lost','void')), cashed_out REAL);
CREATE TABLE IF NOT EXISTS legs (
  id INTEGER PRIMARY KEY, ticket_id INT NOT NULL REFERENCES tickets(id), leg_id TEXT NOT NULL,
  role TEXT NOT NULL CHECK (role IN ('ticket','rejected','other')),
  sport TEXT, sport_key TEXT, event_id TEXT, home TEXT, away TEXT, season INT, week INT, game TEXT, kickoff TEXT,
  market TEXT, player TEXT, team TEXT, side TEXT, point REAL, pick TEXT,
  price REAL, books INT, hit REAL, method TEXT, model_hit REAL, ai_hit REAL, projection REAL, score REAL,
  flags TEXT, worst_line REAL, worst_price TEXT, reason TEXT, risk TEXT, sources TEXT, from_user INT DEFAULT 0,
  actual REAL, result TEXT CHECK (result IN ('won','lost','void')), result_source TEXT, graded_at TEXT);
CREATE INDEX IF NOT EXISTS legs_ticket ON legs(ticket_id);
CREATE INDEX IF NOT EXISTS legs_open ON legs(result, kickoff);
"""
COPY = ("sport sport_key event_id home away season week game kickoff market player team side point pick price books "
        "hit method model_hit projection score worst_line worst_price").split()


def connect() -> sqlite3.Connection:
    DATA.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DATA / "bets.db")
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    if "paper" not in [r["name"] for r in con.execute("PRAGMA table_info(tickets)")]:
        with con:  # practice tickets nobody bets; added as a column so old rows stay as they are
            con.execute("ALTER TABLE tickets ADD COLUMN paper INTEGER NOT NULL DEFAULT 0")
    return con


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _check_notes(draft: dict, notes: dict, known: dict) -> None:
    problems = []
    written = notes.get("legs", {})
    for x in draft["legs"]:
        w = written.get(x["id"], {})
        if not str(w.get("reason", "")).strip():
            problems.append(f"{x['pick']}: no reason")
        guess = w.get("ai_hit")
        if not isinstance(guess, (int, float)) or not 0 < guess < 1:
            problems.append(f"{x['pick']}: ai_hit must be between 0 and 1, like 0.62")
    on = {x["id"] for x in draft["legs"]}
    for i, w in notes.get("rejected", {}).items():
        if i in on:
            problems.append(f"{i} is marked rejected but is on the ticket")
        elif i not in known:
            problems.append(f"rejected leg {i} isn't in the current odds")
        elif not str(w.get("reason", "")).strip():
            problems.append(f"rejected leg {i}: no reason")
    if problems:
        raise BetbotError("Fix the notes before logging. " + "; ".join(problems))


def _add_ticket(con, draft, summary, kind, pair=None, note=None, paper=False) -> int:
    return con.execute(
        "INSERT INTO tickets (created_at,odds_at,sports,kind,pair_id,request,idea,summary,stake,est_payout,hit,paper)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (now(), draft["odds_at"], ",".join(sorted({x["sport"] for x in draft["legs"]})), kind, pair,
         json.dumps(draft["request"]), draft.get("idea"), note, summary["stake"], summary["payout"],
         summary["hit"], int(paper))).lastrowid


def _add_leg(con, tid, x, role, w, from_user=False):
    row = {k: x[k] for k in COPY} | {
        "ticket_id": tid, "leg_id": x["id"], "role": role, "flags": json.dumps(x["flags"]),
        "ai_hit": w.get("ai_hit"), "reason": w.get("reason"), "risk": w.get("risk"),
        "sources": json.dumps(w.get("sources", [])), "from_user": int(from_user)}
    con.execute(f"INSERT INTO legs ({','.join(row)}) VALUES ({','.join('?' * len(row))})", list(row.values()))


def save(draft: dict, notes: dict, current: list, others: list, baseline: tuple | None, paper: bool = False) -> int:
    """notes: {"summary", "legs": {id: {reason, ai_hit, risk, sources}}, "rejected": {id: {reason, ai_hit, sources}}}

    baseline is (picks, summary) for the same request built with no research, kept for comparison.
    """
    known = {x["id"]: x for x in current}
    _check_notes(draft, notes, known)
    mine = set(draft["request"].get("include", []))
    done = {x["id"] for x in draft["legs"]} | set(notes.get("rejected", {}))
    with closing(connect()) as con, con:
        tid = _add_ticket(con, draft, draft["summary"], "researched", note=notes.get("summary"), paper=paper)
        for x in draft["legs"]:
            _add_leg(con, tid, x, "ticket", notes["legs"][x["id"]], x["id"] in mine)
        for i, w in notes.get("rejected", {}).items():
            _add_leg(con, tid, known[i], "rejected", w)
        for x in others:
            if x["id"] not in done:
                _add_leg(con, tid, x, "other", {})
        if baseline:
            picks, summary = baseline
            pair = _add_ticket(con, {**draft, "legs": picks, "idea": None}, summary, "math_only", tid,
                               "Same request, no research. For comparison only.", paper)
            for x in picks:
                _add_leg(con, pair, x, "ticket", {})
    return tid


def spent_this_month(when: datetime | None = None) -> float:
    month = (when or datetime.now()).strftime("%Y-%m")
    with closing(connect()) as con:
        return sum(r["placed_stake"] or 0 for r in con.execute(
            "SELECT placed_at, placed_stake FROM tickets WHERE status='placed'")
            if datetime.fromisoformat(r["placed_at"]).astimezone().strftime("%Y-%m") == month)


def _update(sql: str, args: tuple, tid: int) -> None:
    with closing(connect()) as con, con:
        if not con.execute(sql + " WHERE id=? AND kind='researched' AND paper=0", (*args, tid)).rowcount:
            raise BetbotError(f"There is no real ticket {tid}. Paper tickets can't be marked as bet.")


def placed(tid: int, stake: float, payout: float) -> None:
    if stake <= 0 or payout <= stake:
        raise BetbotError("Stake must be above 0 and the payout must be more than the stake.")
    _update("UPDATE tickets SET status='placed', placed_at=COALESCE(placed_at,?), placed_stake=?, placed_payout=?",
            (now(), stake, payout), tid)


def passed(tid: int) -> None:
    _update("UPDATE tickets SET status='passed', placed_at=NULL, placed_stake=NULL, placed_payout=NULL,"
            " cashed_out=NULL", (), tid)


def cashed(tid: int, amount: float) -> None:
    if amount <= 0:
        raise BetbotError("The cash-out amount must be above 0.")
    if ticket(tid)[0]["status"] != "placed":
        raise BetbotError(f"Ticket {tid} isn't marked as placed yet.")
    _update("UPDATE tickets SET cashed_out=?", (amount,), tid)


def paper_today() -> int:
    """Researched paper tickets already saved for today's games."""
    day = odds.bet_date(datetime.now(timezone.utc))
    with closing(connect()) as con:
        return sum(odds.bet_date(datetime.fromisoformat(r["created_at"])) == day for r in con.execute(
            "SELECT created_at FROM tickets WHERE paper=1 AND kind='researched'"))


def tickets(limit: int = 20, kind: str = "researched", paper: bool = False) -> list:
    with closing(connect()) as con:
        return [dict(r) for r in con.execute(
            "SELECT t.*, (SELECT COUNT(*) FROM legs WHERE ticket_id=t.id AND role='ticket') AS n"
            " FROM tickets t WHERE kind=? AND paper=? ORDER BY id DESC LIMIT ?", (kind, int(paper), limit))]


def ticket(tid: int) -> tuple:
    with closing(connect()) as con:
        t = con.execute("SELECT * FROM tickets WHERE id=?", (tid,)).fetchone()
        if not t:
            raise BetbotError(f"There is no ticket {tid}.")
        return dict(t), [dict(r) for r in con.execute(
            "SELECT * FROM legs WHERE ticket_id=? AND role!='other' ORDER BY role DESC, kickoff, id", (tid,))]
