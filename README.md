# Sports betting bot

## First time
1. Get a free key at https://the-odds-api.com
2. Open this folder in Claude Code and say "set up the betting bot".
3. When it opens `.env` in Notepad, paste the key after `ODDS_API_KEY=` and save.

## Every time
Just talk to it:
- "What's on tonight?"
- "10 legs for Sunday, $10. I like the Bills because Miami's defense is banged up."
- "Build me something for the UFC card Saturday, and throw in the Chiefs game."
- "Get me to about $500 with as few legs as possible."
- "I placed ticket 3, Hard Rock had it at $2,300." / "I cashed out for $85."
- "Grade last night's bets." / "How are the picks doing?"

## Sports
Ready to use: NFL, college football, NBA, WNBA, college basketball, NHL, MLB, UFC, boxing, Premier League, Champions League, MLS. Tennis works by tournament.

The NFL has built-in player stats, injuries and wind. In every other sport, the hit chance comes from sportsbook odds and Claude researches the rest.

## Testing it
Ask for tickets without betting them. Each save also logs the legs Claude rejected and a math-only ticket, so "how are the picks doing?" can show whether the research helps.

## Settings (`config.json`)
- `monthly_cap`: no new tickets once this much is bet in a month
- `default_sports`: what it loads when you don't name a sport
- `sports`: which props to pull. Each costs one odds credit per game.
- `model_weight`: how much the NFL stats model can sway leg choice

## Where the numbers come from
- **Hit chance:** the middle of several sportsbooks' odds, with their margin removed. "Estimated" means only one side was offered, so the margin is assumed.
- **Model (NFL props):** last 10 games weighted to recent ones, with a small opponent adjustment. It breaks ties between legs.
- **Data:** The Odds API, nflverse, and weather by Open-Meteo.com (CC BY 4.0).

It doesn't know Hard Rock's exact price, so check the "skip if" cutoff on each leg.
