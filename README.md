# Job Alert Bot (simple)

Polls Greenhouse and Lever boards, filters by keywords, and posts new matches to one Discord channel.
One file of code (`jobbot.py`), SQLite for dedupe.

## Setup (Linux)
```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env              # add token + channel ID
cp config.example.yaml config.yaml  # set boards and filters
python jobbot.py --dry-run        # fetch + filter only, posts nothing
python jobbot.py                  # run the bot
```
Tests: `pip install pytest pytest-asyncio && pytest`

## Discord setup
1. https://discord.com/developers/applications -> New Application -> Bot -> Reset Token -> paste into `.env` as `DISCORD_TOKEN`.
2. OAuth2 -> URL Generator: scopes `bot` + `applications.commands`; permissions `View Channels`, `Send Messages`, `Embed Links`. Open the URL to invite the bot.
3. Discord Settings -> Advanced -> Developer Mode on. Right-click the channel -> Copy Channel ID -> `DISCORD_CHANNEL_ID`. (Right-click the server -> Copy Server ID -> `DISCORD_GUILD_ID` makes commands appear instantly.)

## Behavior
- Scans at startup, then every `scan_interval_minutes` (no overlapping scans).
- A board's first scan only records existing jobs (set `skip_existing_on_first_scan: false` to announce them).
- Jobs with a missing/invalid link are never announced. Failed posts retry next scan.
- Commands: `/scan` (administrators only) and `/status`.
- A crash between posting and saving could repeat one post; this is the main simplification.
