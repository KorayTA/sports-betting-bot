# Sports betting bot
Parlay research for any sport The Odds API covers. Python (`betbot/`) owns the math and the records. Claude owns the research, the vetoes, the reasons and the conversation. **For setup or anything about bets, read `PARLAY.md` first and follow it.** It covers building tickets, researching each sport, grading and reviewing.

- The user doesn't use a terminal. Run commands for them and report results in plain language.
- Never read, print or commit `.env`. Never place bets or automate a sportsbook site.
- `data/bets.db` is the permanent record. Don't delete or rewrite rows.
- After changing code: `.venv/Scripts/python.exe -m pytest -q`
- `tests/fake_odds.py` makes invented prices for tests. Never show them as real.
- To add a sport, add it to `sports` in `config.json`. Stats and injuries are only built in for the NFL.

Telegram goes through Jarvis. A daily check (`betbot auto`) starts the automatic review. Not built yet: closing odds, dashboard. `HANDOFF.md` has the current status and next steps.
