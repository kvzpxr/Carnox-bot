"""?spawnsconfig  (alias: ?sconfig)  -  Shiny-hunt timer & shiny-steal settings.

How it works
------------
* Admins pick the SH spawn channel(s) and the SH timer (seconds) in ?spawnsconfig.
* When Pokétwo spawns a Pokémon in one of those channels and somebody in the server is shiny
  hunting it, the bot starts the timer (announced in the channel). Only the hunter(s) should
  catch it while the timer runs.
* If somebody who is NOT a hunter of that Pokémon catches it BEFORE the timer ends, that is a
  SHINY STEAL: the bot tells the user in the channel and posts the matching message in the
  configured steal-log channel. A catcher whose Pokétwo catch message contains "+N Shiny chain!"
  is a hunter of that Pokémon too, so that catch is NOT a steal.
* When the timer ends the bot posts "timer ended, you may catch the Pokémon" and everybody
  can catch it (a catch after that is not a steal).

Spawn stats
-----------
* ?spawnsconfig -> "Spawn Stats": pick channels to track (whitelist OR blacklist) and a voice channel.
* The whitelist / blacklist can hold channels AND categories (a category covers every channel inside it).
* Every Pokétwo spawn in a tracked channel is counted. Every 10 / 20 / 30 / 60 minutes (your choice) the bot
  works out how long a spawn takes on average and renames the voice channel to the spawns-per-hour rate
  (e.g. "90 spawns/hour").

recognize.py calls `SpawnConfig.handle_spawn(...)` after it identified a spawn; the cog also
watches Pokétwo's catch messages itself.
"""
import asyncio
import os
import re
import time

import discord
from discord.ext import commands, tasks
from dotenv import load_dotenv
from motor.motor_asyncio import AsyncIOMotorClient

from cogs.poketwo.lockconfig import fmt_ids
from view import layout as ui
from view.theme import DARK_BLUE

load_dotenv()

# ------------------ MONGODB INITIALIZATION ------------------ #
MONGO_URI = os.getenv("MONGO_URI")
mongo_client = AsyncIOMotorClient(MONGO_URI)
db = mongo_client["discord_bot"]
toggles_col = db["p2_config"]          # same document as ?lockconfig; everything lives under `spawns`
shinyhunt_col = db["shinyhunt_ping"]   # written by ?sh (pings.py)

POKETWO_ID = 716390085896962058
SHINY_CHAIN_RE = re.compile(r"\+\d+\s*shiny chain")   # "+1 Shiny chain! (1908)" in Pokétwo's catch message (text is lowercased)
SPAWN_PHRASES = ("a wild pokémon has appeared!", "a new wild pokémon has appeared!",
                 "a wild pokemon has appeared!", "a new wild pokemon has appeared!")

DEFAULT_SPAWNS = {
    "enabled": False,          # master switch of the SH timer
    "naming": True,            # post the Pokémon's name when a spawn is recognised (OFF = pings only)
    "timer": 30,               # seconds
    "channels": [],            # SH spawn channels (the timer only runs there)
    "steal_channel_id": None,  # where the steal message is also posted
    "timer_message": None,     # None = default text below
    "end_message": None,
    "steal_message": None,
    # --- spawn stats (spawns per hour shown on a voice channel) ---
    "stats_enabled": False,
    "stats_mode": "blacklist",         # "whitelist" = only the listed channels, "blacklist" = everything except them
    "stats_channels": [],
    "stats_voice_id": None,            # voice channel renamed to the rate
    "stats_interval": 30,              # minutes between voice channel updates (10 / 20 / 30 / 60)
    "stats_format": "{rate} spawns/hour",
    "stats_last_rate": None,           # last value written to the voice channel
    "stats_last_update": None,
}

STATS_INTERVALS = (10, 20, 30, 60)   # minutes the server can pick from
STATS_DEFAULT_INTERVAL = 30
STATS_TICK_MIN = 5                   # the background loop wakes up this often and updates the guilds that are due
STATS_TOLERANCE = 150                # seconds: an update may come this much earlier than the interval
STATS_MIN_WINDOW = 300           # seconds of data needed before a rate is trusted
STATS_MODES = {"whitelist": ("✅", "Whitelist", "only the selected channels / categories are tracked"),
               "blacklist": ("🚫", "Blacklist", "everything is tracked except the selected channels / categories")}

DEFAULT_MESSAGES = {
    "timer_message": ("✨ **Shiny hunt timer started!**\n"
                      "**{pokemon}** is being shiny hunted by {hunters}\n"
                      "Only they should catch it until the timer ends {ends}.\n"
                      "Anyone else who catches it first is a **shiny steal**."),
    "end_message": "⏰ **Shiny hunt timer ended!** You may now catch **{pokemon}**.",
    "steal_message": ("🚨 **Shiny steal!** {stealer} caught **{pokemon}** before the shiny hunt timer ended.\n"
                      "It was being hunted by {hunters}."),
}

MESSAGE_LABELS = {
    "timer_message": ("Timer Started", "{pokemon} {hunters} {seconds} {ends}"),
    "end_message": ("Timer Ended", "{pokemon} {hunters}"),
    "steal_message": ("Shiny Steal", "{stealer} {pokemon} {hunters} {ends}"),
}


# ------------------ HELPERS ------------------ #
def get_spawns(doc: dict | None) -> dict:
    data = dict(DEFAULT_SPAWNS)
    data.update((doc or {}).get("spawns", {}) or {})
    return data


def render(cfg: dict, key: str, **values) -> str:
    """Fills {placeholders} of a configurable message (unknown placeholders stay as written)."""
    text = cfg.get(key) or DEFAULT_MESSAGES[key]
    for name, value in values.items():
        text = text.replace("{" + name + "}", str(value))
    return text[:4000]


def channel_allowed(cfg: dict, channel) -> bool:
    base = getattr(channel, "parent", None) or channel
    return bool(set(cfg.get("channels", [])) & {channel.id, base.id})


def stats_channel_ok(cfg: dict, channel) -> bool:
    """Whitelist: only listed channels / categories count. Blacklist: everything except the listed ones.

    A listed category covers every channel inside it (threads count as their parent channel).
    """
    base = getattr(channel, "parent", None) or channel
    ids = {channel.id, base.id}
    if getattr(base, "category_id", None):
        ids.add(base.category_id)
    listed = bool(set(cfg.get("stats_channels", [])) & ids)
    return listed if cfg.get("stats_mode") == "whitelist" else not listed


def stats_interval(cfg: dict) -> int:
    value = cfg.get("stats_interval")
    return value if value in STATS_INTERVALS else STATS_DEFAULT_INTERVAL


def fmt_interval(minutes: int) -> str:
    return "1 hour" if minutes == 60 else f"{minutes} minutes"


def format_rate_name(fmt: str, rate: int) -> str:
    return (fmt or DEFAULT_SPAWNS["stats_format"]).replace("{rate}", str(rate))[:100]


def fmt_avg(seconds_per_spawn: float | None) -> str:
    if not seconds_per_spawn:
        return "`n/a`"
    return f"`{seconds_per_spawn:.0f}s`" if seconds_per_spawn < 120 else f"`{seconds_per_spawn / 60:.1f} min`"


def mentions(user_ids) -> str:
    return " ".join(f"<@{u}>" for u in user_ids) or "*nobody*"


def build_timer_embed(cfg: dict, pokemon: str, hunter_ids, end_ts: int) -> discord.Embed:
    return discord.Embed(
        description=render(cfg, "timer_message", pokemon=pokemon.title(), hunters=mentions(hunter_ids),
                           seconds=cfg["timer"], ends=f"<t:{end_ts}:R>"),
        color=DARK_BLUE)


def build_end_embed(cfg: dict, pokemon: str, hunter_ids) -> discord.Embed:
    return discord.Embed(
        description=render(cfg, "end_message", pokemon=pokemon.title(), hunters=mentions(hunter_ids)),
        color=DARK_BLUE)


def build_steal_embed(cfg: dict, pokemon: str, stealer: str, hunter_ids, end_ts: int) -> discord.Embed:
    return discord.Embed(
        description=render(cfg, "steal_message", pokemon=pokemon.title(), stealer=stealer,
                           hunters=mentions(hunter_ids), ends=f"<t:{end_ts}:R>"),
        color=DARK_BLUE)


def build_config_embed(doc: dict) -> discord.Embed:
    cfg = get_spawns(doc)
    on = cfg["enabled"]
    status = ui.section(
        "⏱️ Shiny Hunt Timer",
        ui.line("Status", "✅ `ON`" if on else "❌ `OFF`"),
        ui.line("Timer", f"`{cfg['timer']}s`"),
        ui.line("Naming", "✅ `ON` *(the spawn's name is posted with the pings)*" if cfg["naming"] else "❌ `OFF` *(only the pings are posted, no name)*"),
        ui.line("SH spawn channels", fmt_ids(cfg["channels"], "`None` ⚠️ *(the timer only runs in channels you set)*")),
    )
    steal = ui.section(
        "🚨 Shiny Steal",
        ui.line("Steal log channel", f"<#{cfg['steal_channel_id']}>" if cfg["steal_channel_id"] else "`None` *(only posted in the spawn channel)*"),
    )
    msgs = ui.section(
        "💬 Messages",
        *[ui.line(label, "`Custom`" if cfg.get(key) else "`Default`") + f"  ·  *{ph}*"
          for key, (label, ph) in MESSAGE_LABELS.items()],
    )
    stats_on = cfg["stats_enabled"]
    stats = ui.section("📊 Spawn Stats", ui.line("Status", "✅ `ON`" if stats_on else "❌ `OFF`") +
                       (f"  ·  {STATS_MODES.get(cfg['stats_mode'], STATS_MODES['blacklist'])[1]}  ·  last: "
                        f"`{cfg['stats_last_rate']}/hour`" if stats_on and cfg["stats_last_rate"] is not None else "") +
                       "  ·  *open **Spawn Stats** below to set it up*")
    intro = ("When a Pokémon that someone is **shiny hunting** spawns in a SH spawn channel, the timer starts. "
             "A catch by a non-hunter before it ends is a **shiny steal**; after it ends everyone may catch it.")
    return ui.embed("✨ Spawns Configuration", status, steal, msgs, stats, intro=intro,
                    color=DARK_BLUE,
                    footer="Everything saves instantly • Blank message = default • Lock settings: ?lockconfig")


def build_stats_embed(doc: dict, guild: discord.Guild = None) -> discord.Embed:
    cfg = get_spawns(doc)
    on = cfg["stats_enabled"]
    icon, mode_name, mode_desc = STATS_MODES.get(cfg["stats_mode"], STATS_MODES["blacklist"])
    voice = guild.get_channel(cfg["stats_voice_id"]) if (guild and cfg["stats_voice_id"]) else None
    if voice:
        voice_txt = voice.mention
    elif cfg["stats_voice_id"]:
        voice_txt = "⚠️ *the saved voice channel no longer exists*"
    else:
        voice_txt = "`None` ⚠️ *(pick the voice channel to rename)*"
    if cfg["stats_mode"] == "whitelist":
        chans = fmt_ids(cfg["stats_channels"], "`None` ⚠️ *(whitelist is empty, so nothing is tracked)*")
    else:
        chans = fmt_ids(cfg["stats_channels"], "`None` *(every channel is tracked)*")
    last = cfg["stats_last_rate"]
    if last is not None and cfg["stats_last_update"]:
        last_txt = f"`{last}/hour` · <t:{int(cfg['stats_last_update'])}:R>"
    else:
        last_txt = f"*no update yet — the first one comes within {fmt_interval(stats_interval(cfg))}*"
    tracking = ui.section(
        "📊 Spawn Stats",
        ui.line("Status", "✅ `ON`" if on else "❌ `OFF`"),
        ui.line("Mode", f"{icon} **{mode_name}** — {mode_desc}"),
        ui.line("Channels / categories", chans),
        ui.line("Voice channel", voice_txt),
        ui.line("Update every", f"`{fmt_interval(stats_interval(cfg))}`"),
        ui.line("Name format", f"`{cfg['stats_format']}` → `{format_rate_name(cfg['stats_format'], 90)}`"),
        ui.line("Last update", last_txt),
    )
    how = ("Counts every Pokétwo spawn in the tracked channels, measures how long one spawn takes on average, "
           f"and every **{fmt_interval(stats_interval(cfg))}** renames the voice channel to the spawns-per-hour rate. "
           "You can track / ignore whole **categories** as well as single channels.")
    return ui.embed("📊 Spawn Stats", tracking, intro=how,
                    color=DARK_BLUE,
                    footer="Everything saves instantly • Discord allows only 2 renames / 10 min per channel")


async def save(guild_id: int, updates: dict):
    await toggles_col.update_one({"_id": guild_id}, {"$set": {f"spawns.{k}": v for k, v in updates.items()}}, upsert=True)
    CONFIG_CACHE.pop(guild_id, None)


CONFIG_CACHE: dict = {}      # guild_id -> (time, spawns config), so counting a spawn needs no database call every time


# ------------------ CONFIG UI ------------------ #
class SecondsModal(discord.ui.Modal, title="Set SH Timer"):
    value_input = discord.ui.TextInput(label="Timer (seconds)", placeholder="e.g. 30", required=True, max_length=4)

    def __init__(self, parent: "SpawnConfigView"):
        super().__init__()
        self.parent = parent

    async def on_submit(self, interaction: discord.Interaction):
        try:
            seconds = int(self.value_input.value.strip())
            if not 1 <= seconds <= 3600:
                raise ValueError
        except ValueError:
            return await interaction.response.send_message("❌ Enter a whole number of seconds from 1 to 3600.", ephemeral=True)
        await save(self.parent.guild_id, {"timer": seconds})
        self.parent.doc.setdefault("spawns", {})["timer"] = seconds
        await self.parent.redraw(interaction)


class MessageModal(discord.ui.Modal):
    def __init__(self, parent: "SpawnConfigView", key: str):
        label, placeholders = MESSAGE_LABELS[key]
        super().__init__(title=f"{label} Message")
        self.parent, self.key = parent, key
        current = get_spawns(parent.doc).get(key) or DEFAULT_MESSAGES[key]
        self.text = discord.ui.TextInput(label="Message (blank = default)", style=discord.TextStyle.paragraph,
                                         default=current[:1000], placeholder=f"Placeholders: {placeholders}",
                                         required=False, max_length=1000)
        self.add_item(self.text)

    async def on_submit(self, interaction: discord.Interaction):
        value = self.text.value.strip() or None
        await save(self.parent.guild_id, {self.key: value})
        self.parent.doc.setdefault("spawns", {})[self.key] = value
        await self.parent.redraw(interaction)


class StealChannelPicker(discord.ui.View):
    """Ephemeral channel picker for the steal log channel."""

    def __init__(self, parent: "SpawnConfigView"):
        super().__init__(timeout=600.0)
        self.parent = parent
        self.select = discord.ui.ChannelSelect(placeholder="Choose the steal log channel...",
                                               channel_types=[discord.ChannelType.text, discord.ChannelType.news])
        self.select.callback = self.picked
        self.add_item(self.select)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.parent.author_id

    async def _apply(self, interaction: discord.Interaction, channel_id, text: str):
        await save(self.parent.guild_id, {"steal_channel_id": channel_id})
        self.parent.doc.setdefault("spawns", {})["steal_channel_id"] = channel_id
        await self.parent.refresh_message()
        await interaction.response.edit_message(content=text, view=None)

    async def picked(self, interaction: discord.Interaction):
        channel = self.select.values[0]
        await self._apply(interaction, channel.id, f"✅ Steal log channel set to {channel.mention}")

    @discord.ui.button(label="Clear Setting", style=discord.ButtonStyle.danger, emoji="🗑️")
    async def clear(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._apply(interaction, None, "🗑️ Steal log channel cleared")


class StatsFormatModal(discord.ui.Modal, title="Voice Channel Name"):
    def __init__(self, parent: "StatsView"):
        super().__init__()
        self.parent = parent
        self.fmt = discord.ui.TextInput(label="Name ({rate} = spawns per hour)", max_length=90,
                                        default=get_spawns(parent.doc)["stats_format"], placeholder="{rate} spawns/hour")
        self.add_item(self.fmt)

    async def on_submit(self, interaction: discord.Interaction):
        value = self.fmt.value.strip()
        if "{rate}" not in value:
            return await interaction.response.send_message("❌ The name must contain `{rate}`, e.g. `{rate} spawns/hour`.", ephemeral=True)
        await self.parent.set_value(interaction, "stats_format", value)


class StatsView(discord.ui.View):
    """Sub-screen of ?spawnsconfig: spawns-per-hour stats."""

    def __init__(self, parent: "SpawnConfigView"):
        super().__init__(timeout=600.0)
        self.parent = parent
        self.doc = parent.doc
        self.message: discord.Message | None = parent.message
        cfg = get_spawns(self.doc)

        ch_kwargs = dict(channel_types=[discord.ChannelType.text, discord.ChannelType.news, discord.ChannelType.category],
                         min_values=0, max_values=25, row=0,
                         placeholder=f"Channels / categories to {'track' if cfg['stats_mode'] == 'whitelist' else 'ignore'} (replaces the list)...")
        guild = self.message.guild if self.message else None
        sel = None
        if cfg["stats_channels"]:
            defaults = []
            for cid in cfg["stats_channels"][:25]:
                known = guild.get_channel(cid) if guild else None
                kind = discord.CategoryChannel if isinstance(known, discord.CategoryChannel) else discord.TextChannel
                defaults.append(discord.Object(id=cid, type=kind))
            try:
                sel = discord.ui.ChannelSelect(default_values=defaults, **ch_kwargs)
            except (TypeError, ValueError):
                sel = None
        sel = sel or discord.ui.ChannelSelect(**ch_kwargs)
        sel.callback = self.channels_cb
        self.add_item(sel)

        vc_kwargs = dict(channel_types=[discord.ChannelType.voice], min_values=0, max_values=1, row=1,
                         placeholder="🔊 Voice channel to rename with the spawn rate...")
        vsel = None
        if cfg["stats_voice_id"]:
            try:
                vsel = discord.ui.ChannelSelect(default_values=[discord.Object(id=cfg["stats_voice_id"], type=discord.VoiceChannel)], **vc_kwargs)
            except (TypeError, ValueError):
                vsel = None
        vsel = vsel or discord.ui.ChannelSelect(**vc_kwargs)
        vsel.callback = self.voice_cb
        self.add_item(vsel)

        interval = discord.ui.Select(
            placeholder="⏱️ Update the voice channel every...", row=4,
            options=[discord.SelectOption(label=fmt_interval(m).capitalize(), value=str(m), emoji="⏱️",
                                          default=m == stats_interval(cfg)) for m in STATS_INTERVALS])
        interval.callback = self.interval_cb
        self.add_item(interval)

        on = cfg["stats_enabled"]
        self.btn_on.label = "Stats: ON" if on else "Stats: OFF"
        self.btn_on.style = discord.ButtonStyle.success if on else discord.ButtonStyle.danger
        icon, mode_name, _ = STATS_MODES.get(cfg["stats_mode"], STATS_MODES["blacklist"])
        self.btn_mode.label = f"Mode: {mode_name}"
        self.btn_mode.emoji = icon

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.parent.author_id:
            await interaction.response.send_message("❌ This menu is not for you!", ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass

    async def set_value(self, interaction: discord.Interaction, key: str, value):
        await save(self.parent.guild_id, {key: value})
        self.doc.setdefault("spawns", {})[key] = value
        await self.redraw(interaction)

    async def redraw(self, interaction: discord.Interaction):
        view = StatsView(self.parent)
        embed = build_stats_embed(self.doc, interaction.guild)
        if interaction.response.is_done():
            await interaction.edit_original_response(embed=embed, view=view)
        else:
            await interaction.response.edit_message(embed=embed, view=view)

    async def channels_cb(self, interaction: discord.Interaction):
        await self.set_value(interaction, "stats_channels", [int(v) for v in interaction.data.get("values", [])])

    async def interval_cb(self, interaction: discord.Interaction):
        minutes = int(interaction.data["values"][0])
        if minutes not in STATS_INTERVALS:
            return await interaction.response.send_message("❌ Pick one of the listed intervals.", ephemeral=True)
        await self.set_value(interaction, "stats_interval", minutes)

    async def voice_cb(self, interaction: discord.Interaction):
        values = interaction.data.get("values") or []
        if not values:
            return await self.set_value(interaction, "stats_voice_id", None)
        channel = interaction.guild.get_channel(int(values[0]))
        if channel is None or not channel.permissions_for(interaction.guild.me).manage_channels:
            return await interaction.response.send_message("❌ I need the **Manage Channels** permission on that voice channel to rename it.", ephemeral=True)
        await self.set_value(interaction, "stats_voice_id", channel.id)

    @discord.ui.button(label="Stats", style=discord.ButtonStyle.danger, row=2)
    async def btn_on(self, interaction: discord.Interaction, button: discord.ui.Button):
        new = not get_spawns(self.doc)["stats_enabled"]
        await save(self.parent.guild_id, {"stats_enabled": new})
        self.doc.setdefault("spawns", {})["stats_enabled"] = new
        cog = interaction.client.get_cog("SpawnConfig")
        if cog:
            cog.reset_stats_window(self.parent.guild_id)      # start counting from now
        await self.redraw(interaction)

    @discord.ui.button(label="Mode", style=discord.ButtonStyle.primary, row=2)
    async def btn_mode(self, interaction: discord.Interaction, button: discord.ui.Button):
        new = "blacklist" if get_spawns(self.doc)["stats_mode"] == "whitelist" else "whitelist"
        await self.set_value(interaction, "stats_mode", new)

    @discord.ui.button(label="Voice Name", style=discord.ButtonStyle.secondary, emoji="✏️", row=2)
    async def btn_format(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(StatsFormatModal(self))

    @discord.ui.button(label="Clear Channels", style=discord.ButtonStyle.secondary, row=3)
    async def btn_clear(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.set_value(interaction, "stats_channels", [])

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, emoji="⬅️", row=3)
    async def btn_back(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        self.parent._sync()
        await interaction.response.edit_message(embed=build_config_embed(self.parent.doc), view=self.parent)


class SpawnConfigView(discord.ui.View):
    def __init__(self, author_id: int, guild_id: int, doc: dict):
        super().__init__(timeout=600.0)
        self.author_id = author_id
        self.guild_id = guild_id
        self.doc = doc
        self.message: discord.Message | None = None
        self._sync()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("❌ This menu is not for you!", ephemeral=True)
            return False
        return True

    def _sync(self):
        on = get_spawns(self.doc)["enabled"]
        self.btn_toggle.label = "SH Timer: ON" if on else "SH Timer: OFF"
        self.btn_toggle.style = discord.ButtonStyle.success if on else discord.ButtonStyle.danger
        naming = get_spawns(self.doc)["naming"]
        self.btn_naming.label = "Naming: ON" if naming else "Naming: OFF"
        self.btn_naming.style = discord.ButtonStyle.success if naming else discord.ButtonStyle.danger

    async def redraw(self, interaction: discord.Interaction):
        self._sync()
        embed = build_config_embed(self.doc)
        if interaction.response.is_done():
            await self.refresh_message()
        else:
            await interaction.response.edit_message(embed=embed, view=self)

    async def refresh_message(self):
        self._sync()
        if self.message:
            try:
                await self.message.edit(embed=build_config_embed(self.doc), view=self)
            except discord.HTTPException:
                pass

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass

    # Row 0: SH spawn channels
    @discord.ui.select(cls=discord.ui.ChannelSelect, channel_types=[discord.ChannelType.text, discord.ChannelType.news],
                       placeholder="Select the SH spawn channel(s) (replaces the current list)...",
                       min_values=1, max_values=25, row=0)
    async def select_channels(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        ids = [c.id for c in select.values]
        await save(self.guild_id, {"channels": ids})
        self.doc.setdefault("spawns", {})["channels"] = ids
        await self.redraw(interaction)

    # Row 1: core settings
    @discord.ui.button(label="SH Timer", style=discord.ButtonStyle.danger, row=1)
    async def btn_toggle(self, interaction: discord.Interaction, button: discord.ui.Button):
        new = not get_spawns(self.doc)["enabled"]
        await save(self.guild_id, {"enabled": new})
        self.doc.setdefault("spawns", {})["enabled"] = new
        await self.redraw(interaction)

    @discord.ui.button(label="Set Timer", style=discord.ButtonStyle.primary, emoji="⏱️", row=1)
    async def btn_timer(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(SecondsModal(self))

    @discord.ui.button(label="Steal Log Channel", style=discord.ButtonStyle.primary, emoji="🚨", row=1)
    async def btn_steal_channel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message("Select the steal log channel:", view=StealChannelPicker(self), ephemeral=True)

    @discord.ui.button(label="Naming", style=discord.ButtonStyle.success, emoji="🔎", row=1)
    async def btn_naming(self, interaction: discord.Interaction, button: discord.ui.Button):
        """Turns the Pokémon name in the spawn recognition message on / off (pings are always sent)."""
        new = not get_spawns(self.doc)["naming"]
        await save(self.guild_id, {"naming": new})
        self.doc.setdefault("spawns", {})["naming"] = new
        await self.redraw(interaction)

    @discord.ui.button(label="Clear Channels", style=discord.ButtonStyle.secondary, row=3)
    async def btn_clear_channels(self, interaction: discord.Interaction, button: discord.ui.Button):
        await save(self.guild_id, {"channels": []})
        self.doc.setdefault("spawns", {})["channels"] = []
        await self.redraw(interaction)

    # Row 2: messages
    @discord.ui.button(label="Timer Message", style=discord.ButtonStyle.secondary, emoji="💬", row=2)
    async def btn_timer_msg(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(MessageModal(self, "timer_message"))

    @discord.ui.button(label="End Message", style=discord.ButtonStyle.secondary, emoji="💬", row=2)
    async def btn_end_msg(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(MessageModal(self, "end_message"))

    @discord.ui.button(label="Steal Message", style=discord.ButtonStyle.secondary, emoji="💬", row=2)
    async def btn_steal_msg(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(MessageModal(self, "steal_message"))

    # Row 3: preview / reset
    @discord.ui.button(label="Preview", style=discord.ButtonStyle.secondary, emoji="👁️", row=3)
    async def btn_preview(self, interaction: discord.Interaction, button: discord.ui.Button):
        cfg = get_spawns(self.doc)
        user = interaction.user
        end_ts = int(time.time()) + cfg["timer"]
        embeds = [
            discord.Embed(title="👁️ Preview", color=DARK_BLUE,
                          description="What the bot posts with your current settings.\n*Preview only — nothing was started.*"),
            build_timer_embed(cfg, "Pikachu", [user.id], end_ts),
            build_end_embed(cfg, "Pikachu", [user.id]),
            build_steal_embed(cfg, "Pikachu", user.mention, [user.id], end_ts),
        ]
        chan = interaction.guild.get_channel(cfg["steal_channel_id"]) if cfg["steal_channel_id"] else None
        embeds.append(discord.Embed(
            description=(f"🚨 The steal message is also posted in {chan.mention}." if chan
                         else "🚨 No steal log channel set — the steal message is only posted in the spawn channel."),
            color=DARK_BLUE))
        await interaction.response.send_message(embeds=embeds, ephemeral=True)

    @discord.ui.button(label="Spawn Stats", style=discord.ButtonStyle.primary, emoji="📊", row=3)
    async def btn_stats(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(embed=build_stats_embed(self.doc, interaction.guild), view=StatsView(self))

    @discord.ui.button(label="Reset All", style=discord.ButtonStyle.danger, emoji="🔄", row=3)
    async def btn_reset(self, interaction: discord.Interaction, button: discord.ui.Button):
        await toggles_col.update_one({"_id": self.guild_id}, {"$unset": {"spawns": ""}}, upsert=True)
        CONFIG_CACHE.pop(self.guild_id, None)
        self.doc.pop("spawns", None)
        await self.redraw(interaction)


# ------------------ COG ------------------ #
class SpawnConfig(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        # channel_id -> {"pokemon", "hunters", "end_ts", "spawn_id", "cfg", "task"}
        self.active: dict[int, dict] = {}
        # spawn stats: guild_id -> timestamps of counted spawns in the current window
        self.spawn_times: dict[int, list] = {}
        self.window_start: dict[int, float] = {}
        self.boot = time.time()
        self.stats_loop.start()

    async def cog_unload(self):
        self.stats_loop.cancel()
        for state in self.active.values():
            state["task"].cancel()
        self.active.clear()

    # ---------- spawn stats ----------
    def reset_stats_window(self, guild_id: int):
        self.spawn_times.pop(guild_id, None)
        self.window_start[guild_id] = time.time()

    async def _stats_cfg(self, guild_id: int) -> dict:
        cached = CONFIG_CACHE.get(guild_id)
        if cached and time.time() - cached[0] < 60:
            return cached[1]
        cfg = get_spawns(await toggles_col.find_one({"_id": guild_id}))
        CONFIG_CACHE[guild_id] = (time.time(), cfg)
        return cfg

    async def _count_spawn(self, message: discord.Message):
        cfg = await self._stats_cfg(message.guild.id)
        if cfg["stats_enabled"] and stats_channel_ok(cfg, message.channel):
            self.spawn_times.setdefault(message.guild.id, []).append(time.time())

    @tasks.loop(minutes=STATS_TICK_MIN)
    async def stats_loop(self):
        async for doc in toggles_col.find({"spawns.stats_enabled": True}):
            try:
                await self._update_voice(doc)
            except Exception as e:
                print(f"[spawn stats] {doc.get('_id')}: {e!r}")

    @stats_loop.before_loop
    async def _before_stats(self):
        await self.bot.wait_until_ready()

    async def _update_voice(self, doc: dict):
        guild = self.bot.get_guild(doc["_id"])
        cfg = get_spawns(doc)
        if guild is None or not cfg["stats_voice_id"]:
            return
        now = time.time()
        start = self.window_start.get(guild.id, self.boot)
        elapsed = now - start
        if elapsed < max(STATS_MIN_WINDOW, stats_interval(cfg) * 60 - STATS_TOLERANCE):
            return                                  # not due yet (or not enough data), keep collecting
        count = len([t for t in self.spawn_times.get(guild.id, []) if t >= start])
        self.spawn_times[guild.id] = []
        self.window_start[guild.id] = now
        rate = round(count * 3600 / elapsed)         # = 3600 / (average seconds per spawn)

        voice = guild.get_channel(cfg["stats_voice_id"])
        if not isinstance(voice, discord.VoiceChannel):
            return
        name = format_rate_name(cfg["stats_format"], rate)
        try:
            if voice.name != name:
                await voice.edit(name=name, reason="Spawn stats")
        except discord.HTTPException as e:
            print(f"[spawn stats] couldn't rename {voice.id}: {e!r}")
            return
        await save(guild.id, {"stats_last_rate": rate, "stats_last_update": int(now)})

    # ---------- called by recognize.py for every identified spawn ----------
    async def handle_spawn(self, message: discord.Message, clean_pkm: str, pokemon_name: str, toggles: dict):
        channel = message.channel
        self._clear(channel.id)                       # a new spawn replaces any timer still running here

        cfg = get_spawns(toggles)
        if not cfg["enabled"] or cfg["timer"] <= 0 or not channel_allowed(cfg, channel):
            return
        docs = await shinyhunt_col.find({"guild_id": message.guild.id, "shiny_hunt": clean_pkm},
                                        projection={"user_id": 1}).to_list(length=None)
        hunters = [d["user_id"] for d in docs]
        if not hunters:
            return                                    # nobody hunts it -> nothing to steal

        end_ts = int(time.time()) + cfg["timer"]
        state = {"pokemon": pokemon_name, "hunters": hunters, "end_ts": end_ts, "spawn_id": message.id, "cfg": cfg}
        state["task"] = asyncio.create_task(self._run_timer(channel, state))
        self.active[channel.id] = state
        try:
            await channel.send(embed=build_timer_embed(cfg, pokemon_name, hunters, end_ts))
        except discord.HTTPException:
            self._clear(channel.id)

    def _clear(self, channel_id: int):
        state = self.active.pop(channel_id, None)
        if state:
            state["task"].cancel()
        return state

    async def _run_timer(self, channel: discord.abc.Messageable, state: dict):
        try:
            await asyncio.sleep(state["cfg"]["timer"])
        except asyncio.CancelledError:
            return
        if self.active.get(channel.id) is not state:
            return
        self.active.pop(channel.id, None)
        try:
            await channel.send(embed=build_end_embed(state["cfg"], state["pokemon"], state["hunters"]))
        except discord.HTTPException:
            pass

    # ---------- watches Pokétwo: new spawn / catch ----------
    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.id != POKETWO_ID or not message.guild:
            return
        text = " ".join([message.content] + [f"{e.title or ''} {e.description or ''}" for e in message.embeds]).lower()
        if any(p in text for p in SPAWN_PHRASES):
            await self._count_spawn(message)          # spawn stats (spawns per hour)

        state = self.active.get(message.channel.id)
        if state is None:
            return

        # A new spawn appeared (the recognizer registers its own timer for it a moment later).
        if any(p in text for p in SPAWN_PHRASES):
            if message.id != state["spawn_id"]:
                self._clear(message.channel.id)
            return

        if "you caught a level" not in text:
            return
        found = re.search(r"<@!?(\d+)>", message.content)
        catcher_id = int(found.group(1)) if found else (message.mentions[0].id if message.mentions else None)
        if catcher_id is None:
            return

        self._clear(message.channel.id)               # caught: the timer is over either way
        if catcher_id in state["hunters"]:
            return                                    # the hunter caught it - all good
        # Pokétwo adds "+1 Shiny chain!" to the catch message when the catcher is shiny hunting that
        # Pokémon, so whoever sees it is a hunter (even if they never registered with ?sh) -> no steal.
        if SHINY_CHAIN_RE.search(text):
            return
        await self._announce_steal(message, state, catcher_id)

    async def _announce_steal(self, message: discord.Message, state: dict, catcher_id: int):
        cfg, channel = state["cfg"], message.channel
        stealer = f"<@{catcher_id}>"
        embed = build_steal_embed(cfg, state["pokemon"], stealer, state["hunters"], state["end_ts"])
        log_channel = message.guild.get_channel(cfg["steal_channel_id"]) if cfg.get("steal_channel_id") else None
        has_log = log_channel is not None and log_channel.id != channel.id
        if has_log:
            embed.description = f"{embed.description}\n\n📨 The steal message is also posted in {log_channel.mention}."
        try:
            await channel.send(content=stealer, embed=embed)      # the mention in the text pings the stealer
        except discord.HTTPException:
            pass

        if not has_log:
            return
        log = build_steal_embed(cfg, state["pokemon"], stealer, state["hunters"], state["end_ts"])
        log.title = "🚨 Shiny Steal"
        log.add_field(name="Stealer", value=stealer, inline=True)
        log.add_field(name="Hunter(s)", value=mentions(state["hunters"]), inline=True)
        log.add_field(name="Pokémon", value=state["pokemon"].title(), inline=True)
        log.add_field(name="Channel", value=channel.mention, inline=True)
        log.add_field(name="Time left on timer", value=f"{max(0, state['end_ts'] - int(time.time()))}s", inline=True)
        log.timestamp = discord.utils.utcnow()
        view = discord.ui.View()
        view.add_item(discord.ui.Button(label="Catch message", url=message.jump_url))
        try:
            await log_channel.send(embed=log, view=view)
        except discord.HTTPException:
            pass

    # ---------- command ----------
    @commands.command(name="spawnsconfig", aliases=["sconfig", "spawnconfig"],
                      description="Configure the shiny-hunt timer, SH spawn channels, naming and shiny-steal messages.")
    @commands.has_permissions(manage_guild=True)
    @commands.guild_only()
    async def spawnsconfig(self, ctx: commands.Context):
        doc = await toggles_col.find_one({"_id": ctx.guild.id}) or {"_id": ctx.guild.id}
        view = SpawnConfigView(ctx.author.id, ctx.guild.id, doc)
        view.message = await ctx.reply(embed=build_config_embed(doc), view=view, mention_author=False)


async def setup(bot: commands.Bot):
    await bot.add_cog(SpawnConfig(bot))
