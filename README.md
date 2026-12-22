# Carnox Bot

A multi-purpose Discord bot built with `discord.py` and MongoDB (`motor`), combining server moderation, utility systems, an economy/minigames suite, and Pokétwo helper tools.

---

## Features

### Moderation (`cogs/moderation/`)
- **Channels & Categories**: Create, delete, rename, sync permissions, and (un)lock/(un)hide channels and categories — with optional timed slash-command durations (up to **12h**).
- **Members**: Bans, kicks, timeouts, mutes, nicknames, warnings (capped at **10** per member with configurable auto-punishment rules), welcome messages, leave logs, booster role grants, and AutoMod.
- **Roles**: Create, delete, assign, and remove roles (timed roles capped at **1 year**), plus reaction roles (up to **10** per message, **50** per server).
- **Messages**: Purge, pin, snipe, stickies, sticky reactions, daily/total message counters, and reminders (capped at **30 days** and **20** active per server).

### Utility (`cogs/utility/`)
- **Tickets**: Customizable ticket panels (up to **2** panels per server, **2** active tickets per user, **60s** creation cooldown), button/dropdown styles, optional forms, claim/close controls, and HTML transcripts.
- **Applications**: DM-based application forms (up to **15** forms per server, **1** pending submission per user at a time) with Approve / Deny / Open Ticket review buttons and automatic TTL cleanup.
- **Giveaways**: Interactive giveaways (max **30 days**) with role requirements, bonus entries, message requirements, and automatic expiry cleanup.
- **Verification, Invites, Roll, Guess The Number & Guild Cleanup**: Complete server event and onboarding tools, plus automatic cleanup on guild removal.

### Economy & Games (`cogs/users/`)
- User profiles, balance, daily streaks, banking, shop, gambling (`slots`, `blackjack`, `coinflip`, etc.), and mini-games (`hunt`, `fish`, `beg`, `dig`).

### Pokétwo (`cogs/poketwo/`)
- Spawn recognition (ONNX Runtime), hints, shiny hunt / collection / type / region / reserve pings, AFK ping controls, auto-lock & spawn configuration, catch tracking, starboard, Pokédex info, and full Mass Incense round management (ended session data auto-deleted after **3h–48h**).

---

## Project Structure

```text
carnox-bot/
├── main.py              # Bot entry point & extension loader
├── owner.py             # Owner-only maintenance commands (hidden from help)
├── helpsystem.py        # Dynamic interactive ?help menu
├── errors.py            # Centralized command error handling
├── view/                # Shared UI theme, layout helpers, buttons & embeds
└── cogs/
    ├── moderation/      # category, channels, members, message, role
    ├── utility/         # apply, giveaway, guessthenumber, guildcleanup, invite, roll, ticket, util, verify
    ├── users/           # economy, gamble, game
    └── poketwo/         # catches, extract, hint, lock, lockconfig, massincense, pings, pokeinfo, recognize, spawnsconfig, starboard
```

> **Note:** `cogs/poketwo/data/` (datasets and the ONNX model) is intentionally excluded from Git via `.gitignore`.

---

## Setup

### 1. Prerequisites
- Python **3.10+** (tested on 3.12)
- A MongoDB database (e.g., MongoDB Atlas)
- A Discord bot application with **Message Content** and **Server Members** intents enabled

### 2. Environment Variables
Create a `.env` file in the root directory (never commit it):

```env
TOKEN=your_discord_bot_token
MONGO_URI=your_mongodb_connection_string

# Optional custom emoji overrides
COIN_EMOJI=
GREEN_DOT=
RED_DOT=
```

### 3. Data Folder (Pokétwo)
Because `cogs/poketwo/data/` is ignored in Git, provide your own Pokétwo data files (`model.onnx`, `labels.json`, `config.json`, `pokeinfo.json`, `alt_name.json`, `rare.json`, `regional.json`, `gigantamax.json`, `paradox.json`, `eevos.json`, `pokemonvar.json`) if you use the Pokétwo recognition/info cogs.

### 4. Run the Bot
```bash
python main.py
```

The default prefix is `?`, and slash commands are synced automatically on startup. Use `?help` to browse all available commands.

---

## License

This project is licensed under the [PolyForm Noncommercial License 1.0.0](https://polyformproject.org/licenses/noncommercial/1.0.0).

`Required Notice: Copyright kvzpxr, 2026 (Contact: kasperlam100@gmail.com)`
