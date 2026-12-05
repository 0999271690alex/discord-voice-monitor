<div align="right">

[🇺🇦 Українська](README.md) · **🇬🇧 English**

</div>

# Voice Monitor

A Discord bot that watches voice channels: it keeps an event log, counts statistics, hands out
weekly roles and achievements, and posts leaderboards with funny comparisons. It comes with a
stats website that uses Discord login.

> "In that time you could have lived the entire life of a male mosquito three times over" — that's how
> the bot comments on how long you've been sitting in voice.

**Note:** the bot's interface (commands, messages, jokes, website) is in Ukrainian.

## Features

- **Log.** Joins, leaves, channel switches. Mic, sound, streaming, camera.
  Moderator actions: who **kicked**, **moved** or **server-muted** whom (taken from the audit log).
- **Statistics.** Time in voice, visits, average and longest session, favourite channels, streaks,
  charts by day, hour of day and weekday.
- **Roles of the week.** 17 roles based on stats (from the "voice resident" to the one who silently
  sits muted while others talk), rotated every Sunday.
- **Achievements and records.** 20 achievements in three tiers (🥉 bronze, 🥈 silver, 🥇 gold), some of them secret; collect them all for 💎 platinum.
- **Weekly leaderboard.** Top 3 for each of 16 metrics, posted automatically every Sunday at 20:00.
- **Funny comparisons.** ~360 time facts, ~85 count facts, ~17,000 phrase variants (`fun.py`).
- **Fun.** `/vs` — a duel between two people, `/wrapped` — a month or year recap in slides, 💞 pair of the week.
- **Steam games.** For linked accounts: what someone is playing now, hours this week and all time, who played together; "Games of the week" in the summary and a separate page on the website. One person can have several accounts — time is added up.
- **World of Tanks.** Link by nickname (several accounts per person): battles, win rate, damage and frags per battle, favourite tanks for the week and all time; "Tanks of the week" in the summary, a Tanks page and a profile block on the website. Every Sunday — 🏆 "Tanker of the week" (win rate + damage + frags) with a matching role.
- **PUBG.** Link by nickname: matches, wins, top 10, K/D, damage, season rank; "PUBG of the week" in the summary, a page and a profile block on the website.
- **Counter-Strike 2.** Stats from Steam (matches, K/D, headshots, MVPs) and FACEIT (ELO, level, win rate), taken from the linked Steam account — nothing else to link.
- **Free games.** The bot posts new Epic Games Store and Steam giveaways (full games at 100% off) by itself; `/freegames` shows what is free right now.
- **Music.** What played most and who queues the most (if a music bot runs alongside).
- **Website.** Overview, leaderboard, profiles, history, moderation, music, records, an interactive who-sits-with-whom graph, a yearly activity heatmap and a forecast for today; mobile-friendly.

## Commands

Stats commands take a period: 24 hours, week, month or all time.
Replies are visible only to whoever ran the command.

| Command | Shows |
|---|---|
| `/stats [@user]` | total time, visits, sessions, channels, streak, chart, jokes |
| `/top` | who spends the most time in voice |
| `/online` | who is in voice right now and since when |
| `/forecast` | 🔮 when people are most likely to be in voice today (based on past weeks) |
| `/history [@user]` | recent events |
| `/activity [@user]` | chart by hour of day and weekday |
| `/moderation` | who kicked, moved and muted whom |
| `/summary` | server summary with a chart |
| `/leaderboard [period]` | top 3 for each metric |
| `/vs @user` | a duel across 12 categories with a verdict |
| `/wrapped [@user]` | month / year / all-time recap in slides |
| `/achievements [@user]`, `/records` | achievements and server records |
| `/roles list` | who holds which role and why |
| `/music top`, `/music dj` | music stats |
| `/steam link profile [@user]` | link a Steam account (your own; admins can link others) |
| `/steam games [@user]`, `/steam top` | what a person / the server plays, who played together |
| `/steam unlink [@user] [profile]`, `/steam list` | unlink an account / list linked ones |
| `/wot link nickname [@user]` | link a World of Tanks account (several allowed) |
| `/wot stats [@user]`, `/wot top` | battles, win rate, damage, favourite tanks / top tankers |
| `/wot unlink`, `/wot list` | unlink / list linked ones |
| `/pubg link nickname [@user]`, `/pubg stats`, `/pubg top` | PUBG: link (exact in-game nickname) and stats |
| `/cs stats [@user]`, `/cs top` | CS2 from Steam and FACEIT |
| `/freegames` | what is free right now on Epic Games and Steam |
| `/monhelp` | help |

**Settings** (requires the Manage Server permission):

| Command | |
|---|---|
| `/setup log-channel [#channel]` | where to write the log; without a channel the bot creates a private `#voice-logs` |
| `/setup role-add @role` / `role-remove` | who can see stats (admins always can) |
| `/setup summary-channel #channel` | channel for the weekly summary and leaderboard |
| `/setup achievements-channel [#channel]` | separate channel for achievements and records (creates #досягнення if omitted) |
| `/setup show` | current settings and bot permissions |
| `/roles enable` / `refresh` | turn on weekly roles / recalculate now |

## Installation

### 1. Discord bot

1. https://discord.com/developers/applications → **New Application** → **Bot** → **Reset Token**.
2. **Bot → Privileged Gateway Intents**: enable **Server Members** and **Presence**.
3. **OAuth2 → URL Generator**: scopes `bot`, `applications.commands`; permissions:
   View Channels, Send Messages, Embed Links, Attach Files, Read Message History,
   **View Audit Log**, **Manage Channels**, **Manage Roles**.

### 2. Server (Debian 12 / Ubuntu, as root)

```bash
git clone https://github.com/0999271690alex/discord-voice-monitor /tmp/vm
bash /tmp/vm/deploy/install.sh https://github.com/0999271690alex/discord-voice-monitor
nano /opt/voice-monitor/.env       # DISCORD_TOKEN=...
systemctl start voicemon
journalctl -u voicemon -f
```

Updating: `bash /opt/voice-monitor/deploy/update.sh`.

### 3. Website (optional)

```bash
cp /opt/voice-monitor/voicemon-web.service /etc/systemd/system/
systemctl daemon-reload && systemctl enable --now voicemon-web
```

- The site listens only on `127.0.0.1:8080`. Expose it with any reverse proxy or
  **Tailscale Funnel** (HTTPS, works without a public IP): `tailscale funnel --bg 8080`.
  Inside an LXC container Tailscale needs `/dev/net/tun`.
- In `.env`: `WEB_URL=https://your-domain`, `DISCORD_CLIENT_SECRET=...` (Developer Portal → OAuth2).
- In Developer Portal → OAuth2 → **Redirects** add `https://your-domain/callback`.
- Access is the same as for stats in the bot: the owner, admins and roles from `/setup role-add`.

## `.env` settings

| Variable | Default | |
|---|---|---|
| `DISCORD_TOKEN` | — | bot token (required) |
| `TIMEZONE` | `Europe/Kyiv` | for charts and the weekly summary |
| `SUMMARY_DAY` | `6` | weekday of the summary: 0 = Monday … 6 = Sunday |
| `SUMMARY_HOUR` | `20` | hour of that day to post the summary |
| `LOG_MIC` | `0` | `1` — also log mic on/off to the log channel |
| `DB_PATH` | `data/voice.db` | SQLite database |
| `MUSIC_DB` | `/opt/music-bot/data/plays.db` | music bot database (read-only) |
| `WEB_URL`, `DISCORD_CLIENT_SECRET` | — | for the website |
| `STEAM_API_KEY` | — | for Steam games ([key](https://steamcommunity.com/dev/apikey)); Steam profiles need public "Game details" |
| `WG_APP_ID` | — | for World of Tanks ([developers.wargaming.net](https://developers.wargaming.net/applications/) → Add application, type Server) |
| `WG_REGION` | `eu` | WoT server: `eu`, `na` or `asia` |
| `PUBG_API_KEY` | — | for PUBG ([developer.pubg.com](https://developer.pubg.com)) |
| `FACEIT_API_KEY` | — | for FACEIT ([developers.faceit.com](https://developers.faceit.com), server-side key) |

## How it works

- `bot.py` — the bot (discord.py 2); all data in SQLite (WAL).
- `fun.py` — facts and templates for the funny comparisons.
- `web.py` — the website (FastAPI). It computes stats with the same functions as the bot.
  No inline scripts (strict CSP), security headers, cached static files, charts with Chart.js.

## Limitations

- Time while the bot is offline isn't counted. Open sessions are closed at the last heartbeat (every minute).
- Discord doesn't provide history from before the bot's first start.
- A bot can't tell who is speaking, so "silence" means time muted while others are in the channel.
- Discord merges identical moderator actions into one audit log entry; the bot matches them by time
  and writes "someone" if it can't.
- Let your server members know that voice activity is being recorded.

---

License: [MIT](LICENSE). Charts on the website use [Chart.js](https://www.chartjs.org/) (MIT), bundled in `static/`.
