# Roll cog
#
#   ?roll {max} | ?roll {a} {b}   -> a normal random roll
#   ?rollstart {max} | {a} {b}    -> starts a ROLL EVENT: the bot announces the number first, then everybody
#                                    rolls with ?roll. Whoever rolls that exact number wins.
#   ?roll end                     -> ends the running event
#   ?rollconfig                   -> settings panel (like ?gtnconfig)
#
# During an event a roll does NOT produce a message. The roll is only kept in memory and the bot posts ONE
# "Recent rolls" summary every few seconds (3 by default, see ?rollconfig), so busy channels don't get flooded.
import asyncio
import os
import random
import time
from datetime import datetime, timezone

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv
from motor.motor_asyncio import AsyncIOMotorClient

from view.theme import DARK_BLUE
from view import layout as ui

load_dotenv()

# ------------------ MONGODB INITIALIZATION ------------------ #
MONGO_URI = os.getenv("MONGO_URI")
mongo_client = AsyncIOMotorClient(MONGO_URI)
db = mongo_client["discord_bot"]
roll_config_col = db["roll_config"]

# ------------------ CONSTANTS ------------------ #
DEFAULT_CONFIG = {
    "dm_winners": True,
    "manager_role_id": None,
    "win_role_id": None,
    "required_role_id": None,
    "lock_role_id": None,
    "log_channel_id": None,
    "summary_interval": 3,     # seconds between "Recent rolls" summaries
    "roll_cooldown": 1,        # seconds a member has to wait between two rolls during an event
}
SUMMARY_LINES = 12             # rolls listed per summary (the rest is shown as "+N more")
PENDING_LIMIT = 400            # rolls kept in memory between two summaries
NORMAL_ROLL_COOLDOWN = 2       # seconds between two normal (non-event) rolls

# setting key -> (label, emoji) for the role pickers
ROLE_SETTINGS = {
    "manager_role": ("Manager Role", "🛡️"),
    "win_role": ("Win Role", "🏆"),
    "required_role": ("Required Role", "🔑"),
    "lock_role": ("Lock Role", "🔒"),
}


# ------------------ DATABASE HELPERS ------------------ #
async def get_roll_config(guild_id) -> dict:
    doc = await roll_config_col.find_one({"_id": str(guild_id)}) or {}
    return {**DEFAULT_CONFIG, **{k: v for k, v in doc.items() if k != "_id"}}


async def update_roll_config(guild_id, updates: dict):
    await roll_config_col.update_one({"_id": str(guild_id)}, {"$set": updates}, upsert=True)


# ------------------ EMBED BUILDERS ------------------ #
def build_config_embed(guild: discord.Guild, config: dict) -> discord.Embed:
    role = lambda key: f"<@&{config[key]}>" if config.get(key) else "❌ Not configured"
    log_chan = f"<#{config['log_channel_id']}>" if config.get("log_channel_id") else "❌ Not configured"

    basic = ui.section("📝 Basic Settings", ui.line("DMs to Winners", "**Enabled**" if config.get("dm_winners", True) else "**Disabled**"))
    timing = ui.section(
        "⏱️ Timing",
        ui.line("Recent-rolls summary", f"every **{config['summary_interval']}s**"),
        ui.line("Roll cooldown", f"**{config['roll_cooldown']}s** per member" if config["roll_cooldown"] else "**None**"),
    )
    roles = ui.section(
        "👥 Role Settings",
        ui.line("Manager Role", role("manager_role_id")),
        ui.line("Win Role", role("win_role_id")),
        ui.line("Required Role", role("required_role_id")),
        ui.line("Lock Role", role("lock_role_id")),
    )
    channels = ui.section("📺 Channel Settings", ui.line("Log Channel", log_chan))
    return ui.embed("🎲 Roll Event — Server Configuration", basic, timing, roles, channels,
                    color=DARK_BLUE, footer="Everything saves instantly")


def build_start_embed(low: int, high: int, number: int) -> discord.Embed:
    return discord.Embed(
        title="🎲 Roll Event Started!",
        description=(f"The number is **{number}**\n"
                     f"Range: **{low}** – **{high}**\n\n"
                     f"Type `?roll` — roll exactly **{number}** to win!\n"
                     "*Recent rolls are shown in one summary every few seconds.*"),
        color=DARK_BLUE)


def build_summary_embed(rolls: list, number: int, total: int, players: int, dropped: int = 0, winner_roll: bool = False) -> discord.Embed:
    shown = rolls[-SUMMARY_LINES:]
    hidden = len(rolls) - len(shown) + dropped
    lines = [f"{'🎯' if value == number else '🎲'} **{name}** — `{value}`" for name, value in shown]
    if hidden > 0:
        lines.insert(0, f"*…and {hidden} earlier roll(s)*")
    embed = discord.Embed(title="🎲 Recent rolls", description="\n".join(lines) or "*No rolls*",
                          color=DARK_BLUE)
    embed.set_footer(text=f"Number: {number} • {total} roll(s) so far • {players} player(s)")
    return embed


def build_win_embed(name: str, number: int, total: int, players: int, seconds: int) -> discord.Embed:
    # No mention in here: the winner is pinged once, in the message text above this embed.
    embed = discord.Embed(
        title="🎉 We Have a Winner!",
        description=f"**{name}** rolled **{number}** — the number!",
        color=discord.Color.green())
    embed.add_field(name="Total rolls", value=f"{total:,}", inline=True)
    embed.add_field(name="Players", value=f"{players:,}", inline=True)
    embed.add_field(name="Duration", value=f"{seconds}s", inline=True)
    return embed


def build_dm_embed(number: int, guild_name: str) -> discord.Embed:
    return discord.Embed(
        title="🎉 Congratulations!",
        description=f"You rolled **{number}** and won the roll event in **{guild_name}**!",
        color=discord.Color.green())


def build_log_embed(winner: discord.abc.User, starter_id: int, number: int, total: int, players: int,
                    seconds: int, channel, cancelled_by=None) -> discord.Embed:
    if cancelled_by:
        embed = discord.Embed(title="📊 Roll Event - Cancelled", color=DARK_BLUE, timestamp=datetime.now(timezone.utc))
        embed.add_field(name="Ended By", value=cancelled_by.mention, inline=True)
    else:
        embed = discord.Embed(title="📊 Roll Event - Ended", color=DARK_BLUE, timestamp=datetime.now(timezone.utc))
        embed.add_field(name="Winner", value=winner.mention, inline=True)
    embed.add_field(name="Started By", value=f"<@{starter_id}>", inline=True)
    embed.add_field(name="Number", value=str(number), inline=True)
    embed.add_field(name="Total Rolls", value=str(total), inline=True)
    embed.add_field(name="Players", value=str(players), inline=True)
    embed.add_field(name="Duration", value=f"{seconds}s", inline=True)
    embed.add_field(name="Channel", value=channel.mention, inline=True)
    return embed


# ------------------ CONFIG UI ------------------ #
def _is_admin_msg(interaction: discord.Interaction) -> bool:
    return interaction.user.guild_permissions.administrator


class NumberModal(discord.ui.Modal):
    def __init__(self, guild_id: str, key: str, title: str, label: str, lowest: int, highest: int, parent_view: "RollConfigView"):
        super().__init__(title=title)
        self.guild_id, self.key, self.lowest, self.highest, self.parent_view = guild_id, key, lowest, highest, parent_view
        self.value_input = discord.ui.TextInput(label=label, placeholder=f"{lowest} - {highest}", max_length=3)
        self.add_item(self.value_input)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            value = int(self.value_input.value.strip())
            if not (self.lowest <= value <= self.highest):
                raise ValueError
        except ValueError:
            return await interaction.response.send_message(f"❌ Enter a whole number from {self.lowest} to {self.highest}.", ephemeral=True)
        await update_roll_config(self.guild_id, {self.key: value})
        await self.parent_view.redraw(interaction, edit_response=True)


class PickerView(discord.ui.View):
    """Ephemeral role / channel picker. The choice is saved immediately and the config message updates."""

    def __init__(self, guild_id: str, key: str, label: str, parent_view: "RollConfigView", channel: bool = False):
        super().__init__(timeout=600.0)
        self.guild_id, self.key, self.label, self.parent_view = guild_id, key, label, parent_view
        if channel:
            sel = discord.ui.ChannelSelect(placeholder="Choose a channel...", channel_types=[discord.ChannelType.text])
        else:
            sel = discord.ui.RoleSelect(placeholder="Choose a role...")
        sel.callback = self.picked
        self.add_item(sel)
        self._select = sel

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return _is_admin_msg(interaction)

    async def picked(self, interaction: discord.Interaction):
        chosen = self._select.values[0]
        await update_roll_config(self.guild_id, {self.key: chosen.id})
        await self.parent_view.refresh_message()
        await interaction.response.edit_message(content=f"✅ **{self.label}** set to {chosen.mention}", view=None)

    @discord.ui.button(label="Clear Setting", style=discord.ButtonStyle.danger, emoji="🗑️")
    async def clear(self, interaction: discord.Interaction, button: discord.ui.Button):
        await update_roll_config(self.guild_id, {self.key: None})
        await self.parent_view.refresh_message()
        await interaction.response.edit_message(content=f"🗑️ **{self.label}** cleared", view=None)


class SettingSelect(discord.ui.Select):
    def __init__(self):
        options = [
            discord.SelectOption(label="Toggle DM to Winners", value="toggle_dm", emoji="✉️"),
            discord.SelectOption(label="Set Manager Role", value="manager_role", emoji="🛡️"),
            discord.SelectOption(label="Set Win Role", value="win_role", emoji="🏆"),
            discord.SelectOption(label="Set Required Role", value="required_role", emoji="🔑"),
            discord.SelectOption(label="Set Lock Role", value="lock_role", emoji="🔒"),
            discord.SelectOption(label="Set Log Channel", value="log_channel", emoji="📺"),
            discord.SelectOption(label="Set Summary Interval", value="summary_interval", emoji="⏱️"),
            discord.SelectOption(label="Set Roll Cooldown", value="roll_cooldown", emoji="⌛"),
            discord.SelectOption(label="Reset All Settings", value="reset", emoji="🔄"),
        ]
        super().__init__(placeholder="Select a configuration setting to modify...", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        view: RollConfigView = self.view
        guild_id = view.guild_id
        choice = self.values[0]

        if choice == "toggle_dm":
            config = await get_roll_config(guild_id)
            await update_roll_config(guild_id, {"dm_winners": not config["dm_winners"]})
            await view.redraw(interaction)
        elif choice == "reset":
            await update_roll_config(guild_id, dict(DEFAULT_CONFIG))
            await view.redraw(interaction)
        elif choice == "log_channel":
            await interaction.response.send_message("Select the log channel:", view=PickerView(guild_id, "log_channel_id", "Log Channel", view, channel=True), ephemeral=True)
        elif choice == "summary_interval":
            await interaction.response.send_modal(NumberModal(guild_id, "summary_interval", "Summary Interval", "Seconds between summaries", 1, 30, view))
        elif choice == "roll_cooldown":
            await interaction.response.send_modal(NumberModal(guild_id, "roll_cooldown", "Roll Cooldown", "Seconds between two rolls (0 = none)", 0, 10, view))
        else:
            label = ROLE_SETTINGS[choice][0]
            await interaction.response.send_message(f"Select a role for **{label}**:", view=PickerView(guild_id, f"{choice}_id", label, view), ephemeral=True)


class RollConfigView(discord.ui.View):
    def __init__(self, author_id: int, guild: discord.Guild):
        super().__init__(timeout=600.0)
        self.author_id = author_id
        self.guild = guild
        self.guild_id = str(guild.id)
        self.message: discord.Message | None = None
        self.add_item(SettingSelect())

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("❌ This menu is not for you!", ephemeral=True)
            return False
        return True

    async def redraw(self, interaction: discord.Interaction, edit_response: bool = False):
        embed = build_config_embed(self.guild, await get_roll_config(self.guild_id))
        if edit_response or interaction.response.is_done():
            await self.refresh_message(embed)
            if not interaction.response.is_done():
                await interaction.response.defer()
        else:
            await interaction.response.edit_message(embed=embed, view=self)

    async def refresh_message(self, embed: discord.Embed | None = None):
        if self.message is None:
            return
        embed = embed or build_config_embed(self.guild, await get_roll_config(self.guild_id))
        try:
            await self.message.edit(embed=embed, view=self)
        except discord.HTTPException:
            pass

    @discord.ui.button(label="Preview", style=discord.ButtonStyle.secondary, emoji="👁️", row=1)
    async def preview(self, interaction: discord.Interaction, button: discord.ui.Button):
        config = await get_roll_config(self.guild_id)
        user = interaction.user
        sample = [(user.display_name, 12), ("Another player", 87), (user.display_name, 42)]
        embeds = [
            discord.Embed(title="👁️ Preview", description="Messages a roll event sends with your current settings.\n*Preview only — no event was started.*", color=DARK_BLUE),
            build_start_embed(1, 100, 42),
            build_summary_embed(sample, 42, 3, 2),
            build_win_embed(user.display_name, 42, 3, 2, 9),
        ]
        if config["dm_winners"]:
            embeds.append(build_dm_embed(42, interaction.guild.name))
        else:
            embeds.append(discord.Embed(description="✉️ Winner DMs are **disabled**, so no DM is sent.", color=DARK_BLUE))
        log_chan = interaction.guild.get_channel(config["log_channel_id"]) if config.get("log_channel_id") else None
        if log_chan:
            embeds.append(build_log_embed(user, user.id, 42, 3, 2, 9, log_chan))
        else:
            embeds.append(discord.Embed(description="📺 No log channel set, so no event log is posted.", color=DARK_BLUE))
        await interaction.response.send_message(embeds=embeds, ephemeral=True)

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


# ------------------ COG ------------------ #
class Roll(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.events: dict[int, dict] = {}              # channel_id -> running roll event
        self.normal_cooldowns: dict[int, float] = {}   # user_id -> last normal roll
        self.active_config: dict[str, RollConfigView] = {}

    async def cog_unload(self):
        for event in self.events.values():
            task = event.get("task")
            if task:
                task.cancel()
        self.events.clear()

    # ---------- helpers ----------
    @staticmethod
    def _parse_range(args) -> tuple[int, int] | None:
        """`100` -> (1, 100)   |   `5 20` -> (5, 20). None when the arguments are not numbers."""
        try:
            nums = [int(a) for a in args]
        except ValueError:
            return None
        if len(nums) == 1:
            nums = [1, nums[0]]
        if len(nums) != 2:
            return None
        return min(nums), max(nums)

    @staticmethod
    def _can_manage(member: discord.Member, config: dict) -> bool:
        if member.guild_permissions.administrator:
            return True
        role_id = config.get("manager_role_id")
        return bool(role_id and any(r.id == role_id for r in member.roles))

    async def send_missing_args(self, ctx, usage: str):
        await ctx.send(embed=discord.Embed(title="⚠️ Missing Arguments", description=f"Usage: `{usage}`", color=discord.Color.gold()), ephemeral=True)

    # ---------- event engine ----------
    async def _flush_loop(self, channel_id: int):
        """Every few seconds: one summary of the rolls made since the previous one."""
        try:
            while True:
                event = self.events.get(channel_id)
                if event is None:
                    return
                await asyncio.sleep(event["cfg"]["summary_interval"])
                event = self.events.get(channel_id)
                if event is None:
                    return
                if event["pending"]:
                    await self._post_summary(event)
        except asyncio.CancelledError:
            pass

    async def _post_summary(self, event: dict, winner_roll: bool = False):
        rolls, dropped = event["pending"], event["dropped"]
        event["pending"], event["dropped"] = [], 0
        if not rolls:
            return
        embed = build_summary_embed(rolls, event["number"], event["total"], len(event["players"]), dropped, winner_roll)
        channel, old = event["channel"], event.get("summary")
        try:
            event["summary"] = await channel.send(embed=embed)
        except discord.HTTPException:
            return
        if old is not None:                         # keep the channel tidy: only the newest summary stays
            try:
                await old.delete()
            except discord.HTTPException:
                pass

    def _stop_event(self, channel_id: int) -> dict | None:
        event = self.events.pop(channel_id, None)
        if event and event.get("task"):
            event["task"].cancel()
        return event

    async def _event_roll(self, channel: discord.abc.Messageable, member: discord.Member, event: dict, reply_ctx=None):
        """One roll during an event: stored in memory, no message. Only a winning roll speaks."""
        cfg = event["cfg"]
        required = cfg.get("required_role_id")
        if required and not any(r.id == required for r in member.roles):
            if reply_ctx is not None:
                try:
                    await reply_ctx.reply(f"🔑 You need the <@&{required}> role to take part in this roll event.", mention_author=False, delete_after=5)
                except discord.HTTPException:
                    pass
            return

        now = time.monotonic()
        if now - event["cooldowns"].get(member.id, 0) < cfg["roll_cooldown"]:
            return                                   # too fast: ignore silently (no spam either way)
        event["cooldowns"][member.id] = now

        rolled = random.randint(event["low"], event["high"])
        event["total"] += 1
        event["players"].add(member.id)
        event["pending"].append((member.display_name, rolled))
        if len(event["pending"]) > PENDING_LIMIT:
            del event["pending"][0]
            event["dropped"] += 1

        if rolled == event["number"]:
            await self._win(channel, member, event, rolled)

    async def _win(self, channel, member: discord.Member, event: dict, rolled: int):
        # The event is removed straight away (no await before this), so only the first matching roll can win.
        if self.events.get(channel.id) is not event:
            return
        self._stop_event(channel.id)
        guild, cfg = channel.guild, event["cfg"]
        seconds = int(time.monotonic() - event["started"])

        await self._post_summary(event, winner_roll=True)          # show the last rolls, including the winning one
        await channel.send(
            content=f"🎉 Congratulations {member.mention}!",       # the ONLY mention: it pings once
            embed=build_win_embed(member.display_name, rolled, event["total"], len(event["players"]), seconds))

        if cfg.get("win_role_id") and (role := guild.get_role(cfg["win_role_id"])):
            try:
                await member.add_roles(role, reason="Won a roll event")
            except discord.HTTPException:
                pass
        if cfg.get("lock_role_id") and (lock_role := guild.get_role(cfg["lock_role_id"])):
            try:
                overwrite = channel.overwrites_for(lock_role)
                overwrite.send_messages = False
                await channel.set_permissions(lock_role, overwrite=overwrite)
            except discord.HTTPException:
                pass
        if cfg.get("dm_winners", True):
            view = discord.ui.View()
            view.add_item(discord.ui.Button(label="Channel", url=channel.jump_url, style=discord.ButtonStyle.link))
            try:
                await member.send(embed=build_dm_embed(rolled, guild.name), view=view)
            except discord.HTTPException:
                pass
        if cfg.get("log_channel_id") and (log_chan := guild.get_channel(cfg["log_channel_id"])):
            try:
                await log_chan.send(embed=build_log_embed(member, event["host_id"], event["number"], event["total"],
                                                          len(event["players"]), seconds, channel))
            except discord.HTTPException:
                pass

    # ---------- commands ----------
    @commands.command(name="roll", usage="?roll {num1} {num2}  |  ?roll {max}  |  ?roll end")
    @commands.guild_only()
    async def roll(self, ctx: commands.Context, *args: str):
        """Rolls a random number. During a roll event, `?roll` is your try. `?roll end` stops the event (admin / manager)."""
        event = self.events.get(ctx.channel.id)

        if args and args[0].lower() == "end":
            config = event["cfg"] if event else await get_roll_config(ctx.guild.id)
            if not self._can_manage(ctx.author, config):
                return await ctx.reply("❌ Only administrators (or the manager role) can end a roll event.", mention_author=False)
            if not event:
                return await ctx.reply("❌ There is no roll event running in this channel.", mention_author=False)
            self._stop_event(ctx.channel.id)
            await self._post_summary(event)
            seconds = int(time.monotonic() - event["started"])
            await ctx.send(embed=discord.Embed(
                title="🛑 Roll Event Ended",
                description=(f"Nobody rolled the number — it was **{event['number']}** (between {event['low']} and {event['high']}).\n"
                             f"**{event['total']:,}** roll(s) by **{len(event['players'])}** player(s)."),
                color=DARK_BLUE))
            cfg = event["cfg"]
            if cfg.get("log_channel_id") and (log_chan := ctx.guild.get_channel(cfg["log_channel_id"])):
                try:
                    await log_chan.send(embed=build_log_embed(None, event["host_id"], event["number"], event["total"],
                                                              len(event["players"]), seconds, ctx.channel, cancelled_by=ctx.author))
                except discord.HTTPException:
                    pass
            return

        # --- during a roll event ---
        if event:
            if args:
                return await ctx.reply("❌ You are only able to do `?roll` during a roll event.", mention_author=False, delete_after=5)
            return await self._event_roll(ctx.channel, ctx.author, event, reply_ctx=ctx)

        # --- normal roll ---
        if not args:
            return await ctx.reply("⚠️ Usage: `?roll {num1} {num2}` or `?roll {max}`", mention_author=False)
        now = time.monotonic()
        if now - self.normal_cooldowns.get(ctx.author.id, 0) < NORMAL_ROLL_COOLDOWN:
            return
        self.normal_cooldowns[ctx.author.id] = now
        rng = self._parse_range(args)
        if rng is None:
            return await ctx.reply("❌ Please give whole numbers, e.g. `?roll 1 100` or `?roll 20`.", mention_author=False)
        low, high = rng
        await ctx.reply(f"🎲 You rolled a **{random.randint(low, high)}** (between {low} and {high}).", mention_author=False)

    @commands.command(name="rollstart", usage="?rollstart {num1} {num2}  |  ?rollstart {max}", extras={"admin": True})
    @commands.guild_only()
    async def rollstart(self, ctx: commands.Context, *args: str):
        """Starts a roll event: the bot announces the number, then everyone rolls with `?roll` — roll that number to win."""
        config = await get_roll_config(ctx.guild.id)
        if not self._can_manage(ctx.author, config):
            return await ctx.reply("❌ Only administrators (or the manager role) can start a roll event.", mention_author=False)
        if ctx.channel.id in self.events:
            return await ctx.reply("❌ A roll event is already running here. Use `?roll end` to stop it.", mention_author=False)
        if not args:
            return await ctx.reply("⚠️ Usage: `?rollstart {num1} {num2}` or `?rollstart {max}`", mention_author=False)
        rng = self._parse_range(args)
        if rng is None:
            return await ctx.reply("❌ Please give whole numbers, e.g. `?rollstart 1 100` or `?rollstart 50`.", mention_author=False)
        low, high = rng
        if high - low < 1:
            return await ctx.reply("❌ The range needs at least two different numbers.", mention_author=False)

        number = random.randint(low, high)
        event = {
            "low": low, "high": high, "number": number, "host_id": ctx.author.id, "cfg": config,
            "channel": ctx.channel, "started": time.monotonic(),
            "pending": [], "dropped": 0, "total": 0, "players": set(), "cooldowns": {}, "summary": None,
        }
        self.events[ctx.channel.id] = event
        event["task"] = asyncio.create_task(self._flush_loop(ctx.channel.id))
        await ctx.send(embed=build_start_embed(low, high, number))

    # ---------- config ----------
    @commands.hybrid_command(name="rollconfig", aliases=["rconfig"], description="Configure roll event settings for this server.")
    @commands.has_permissions(administrator=True)
    @commands.guild_only()
    async def rollconfig(self, ctx: commands.Context):
        guild_key = str(ctx.guild.id)
        old = self.active_config.get(guild_key)
        if old is not None:                      # only the newest config panel stays active
            await old.on_timeout()
            old.stop()

        config = await get_roll_config(ctx.guild.id)
        view = RollConfigView(ctx.author.id, ctx.guild)
        view.message = await ctx.send(embed=build_config_embed(ctx.guild, config), view=view)
        self.active_config[guild_key] = view


async def setup(bot: commands.Bot):
    await bot.add_cog(Roll(bot))
