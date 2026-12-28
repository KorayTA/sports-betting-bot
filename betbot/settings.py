import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(os.environ.get("BETBOT_DATA", ROOT / "data"))


class BetbotError(Exception):
    """A problem the user can fix. Shown as one plain line."""


def config() -> dict:
    return json.loads((ROOT / "config.json").read_text(encoding="utf-8"))


def api_key() -> str:
    key = os.environ.get("ODDS_API_KEY", "")
    env = ROOT / ".env"
    if not key and env.exists():
        for line in env.read_text(encoding="utf-8-sig").splitlines():
            name, _, value = line.partition("=")
            if name.strip() == "ODDS_API_KEY":
                key = value.strip().strip("'\"")
    if not key and not env.exists():
        env.write_text("ODDS_API_KEY=\n", encoding="utf-8")
    if not key:
        raise BetbotError(
            "No odds key yet. Get a free one at https://the-odds-api.com, open .env in "
            "Notepad, paste it after ODDS_API_KEY= and save."
        )
    return key


def write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, indent=1), encoding="utf-8")
    tmp.replace(path)


def read_json(path: Path, missing: str):
    if not path.exists():
        raise BetbotError(missing)
    return json.loads(path.read_text(encoding="utf-8"))
