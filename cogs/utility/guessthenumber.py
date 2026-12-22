import discord
from view.theme import DARK_BLUE
from view import layout as ui
from discord.ext import commands, tasks
from discord import app_commands
import random
import asyncio
from datetime import datetime, timedelta, timezone
import os
from dotenv import load_dotenv
from motor.motor_asyncio import AsyncIOMotorClient

# Load environment variables
load_dotenv()

# ------------------ MONGODB INITIALIZATION ------------------ #
MONGO_URI = os.getenv("MONGO_URI")
mongo_client = AsyncIOMotorClient(MONGO_URI)
db = mongo_client["discord_bot"]

gtn_config_col = db["gtn_config"]
gtn_games_col = db["gtn_games"]

# A game nobody wins is closed (and removed from the database) after this long
GAME_MAX_AGE = timedelta(days=1)

# Active view tracker to disable previous config panel messages
active_config_messages = {}  # guild_id: (message_obj, view_obj)


# ------------------ DATABASE HELPERS ------------------ #
async def get_gtn_config(guild_id: str) -> dict:
    config = await gtn_config_col.find_one({"guild_id": guild_id})
    if not config:
        config = {
            "guild_id": guild_id,
            "dm_winners": True,
            "manager_role_id": None,
            "win_role_id": None,
            "required_role_id": None,
            "lock_role_id": None,
            "log_channel_id": None,
        }
        await gtn_config_col.insert_one(config)
    return config


async def update_gtn_config(guild_id: str, updates: dict):
    await gtn_config_col.update_one({"guild_id": guild_id}, {"$set": updates}, upsert=True)


async def get_active_game(channel_id: int) -> dict:
    return await gtn_games_col.find_one({"channel_id": channel_id})


async def save_active_game(game_data: dict):
    await gtn_games_col.update_one(
        {"channel_id": game_data["channel_id"]},
        {"$set": game_data},
        upsert=True
    )


async def delete_active_game(channel_id: int):
    await gtn_games_col.delete_one({"channel_id": channel_id})


# ------------------ EMBED BUILDER ------------------ #
def build_config_embed(guild: discord.Guild, config: dict) -> discord.Embed:
    dm_status = "**Enabled**" if config.get("dm_winners", True) else "**Disabled**"
    role = lambda key: f"<@&{config[key]}>" if config.get(key) else "❌ Not configured"
    log_chan = f"<#{config['log_channel_id']}>" if config.get("log_channel_id") else "❌ Not configured"

    basic = ui.section(
        "📝 Basic Settings",
        ui.line("DMs to Winners", dm_status),
        ui.line("Auto Reaction Hints", "**Disabled**"),
        ui.line("Auto Restart Games", "**Disabled**"),
    )
    roles = ui.section(
        "👥 Role Settings",
        ui.line("Manager Role", role("manager_role_id")),
        ui.line("Win Role", role("win_role_id")),
        ui.line("Required Role", role("required_role_id")),
        ui.line("Lock Role", role("lock_role_id")),
    )
    channels = ui.section("📺 Channel Settings", ui.line("Log Channel", log_chan))
    return ui.embed("🔧 Guess The Number — Server Configuration", basic, roles, channels,
                    color=DARK_BLUE, footer="Everything saves instantly")


# ------------------ GAME MESSAGE BUILDERS ------------------ #
def build_start_embed(min_val: int, max_val: int, prize: str) -> discord.Embed:
    return discord.Embed(
        title="❕ Game Started",
        description=f"Guess a number between **{min_val}** and **{max_val}**\nCorrect guesses will get **{prize}**",
        color=DARK_BLUE
    )


def build_win_embed(winner: discord.abc.User, target: int, guesses: int) -> discord.Embed:
    return discord.Embed(
        title="🎉 We Have a Winner!",
        description=f"**{winner.display_name}** guessed the correct number **{target}** after **{guesses}** guesses!",   # the ping itself is the message text above
        color=discord.Color.green()
    )


def build_dm_embed(winner: discord.abc.User, target: int, guesses: int, guild_name: str) -> discord.Embed:
    return discord.Embed(
        title="🎉 Congratulations!",
        description=f"{winner.mention}\nYou guessed the correct number **{target}** after **{guesses}** guesses in **{guild_name}**",
        color=discord.Color.green()
    )


def build_log_embed(winner, starter_id: int, target: int, guesses: int, duration_sec: int, channel) -> discord.Embed:
    embed = discord.Embed(title="📊 Guess The Number - Game Ended", color=DARK_BLUE, timestamp=datetime.now(timezone.utc))
    embed.add_field(name="Winner", value=winner.mention, inline=True)
    embed.add_field(name="Started By", value=f"<@{starter_id}>", inline=True)
    embed.add_field(name="Target Number", value=str(target), inline=True)
    embed.add_field(name="Total Guesses", value=str(guesses), inline=True)
    embed.add_field(name="Duration", value=f"{duration_sec}s", inline=True)
    embed.add_field(name="Channel", value=channel.mention, inline=True)
    return embed


# ------------------ INTERACTIVE UI COMPONENTS ------------------ #
class SettingSelect(discord.ui.Select):
    def __init__(self):
        options = [
            discord.SelectOption(label="Toggle DM to Winners", value="toggle_dm", emoji="✉️"),
            discord.SelectOption(label="Set Manager Role", value="manager_role", emoji="🛡️"),
            discord.SelectOption(label="Set Win Role", value="win_role", emoji="🏆"),
            discord.SelectOption(label="Set Required Role", value="required_role", emoji="🔑"),
            discord.SelectOption(label="Set Lock Role", value="lock_role", emoji="🔒"),
            discord.SelectOption(label="Set Log Channel", value="log_channel", emoji="📺"),
            discord.SelectOption(label="Reset All Settings", value="reset", emoji="🔄")
        ]
        super().__init__(placeholder="Select a configuration setting to modify...", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        guild_id = str(interaction.guild.id)
        config = await get_gtn_config(guild_id)
        selection = self.values[0]

        if selection == "toggle_dm":
            new_val = not config.get("dm_winners", True)
            await update_gtn_config(guild_id, {"dm_winners": new_val})
            config["dm_winners"] = new_val
            embed = build_config_embed(interaction.guild, config)
            await interaction.response.edit_message(embed=embed)

        elif selection == "reset":
            reset_data = {
                "dm_winners": True,
                "manager_role_id": None,
                "win_role_id": None,
                "required_role_id": None,
                "lock_role_id": None,
                "log_channel_id": None,
            }
            await update_gtn_config(guild_id, reset_data)
            embed = build_config_embed(interaction.guild, reset_data)
            await interaction.response.edit_message(embed=embed)

        elif selection == "log_channel":
            view = ChannelPickerView(guild_id, self.view)
            await interaction.response.send_message("Select a log channel:", view=view, ephemeral=True)

        else:
            view = RolePickerView(guild_id, selection, self.view)
            await interaction.response.send_message(f"Select a role for **{selection.replace('_', ' ').title()}**:", view=view, ephemeral=True)


class RolePickerView(discord.ui.View):
    def __init__(self, guild_id: str, setting_key: str, parent_view: discord.ui.View):
        super().__init__(timeout=600.0)
        self.guild_id = guild_id
        self.setting_key = setting_key
        self.parent_view = parent_view

    @discord.ui.select(cls=discord.ui.RoleSelect, placeholder="Choose a role...")
    async def select_role(self, interaction: discord.Interaction, select: discord.ui.RoleSelect):
        selected_role = select.values[0]
        await update_gtn_config(self.guild_id, {f"{self.setting_key}_id": selected_role.id})
        
        config = await get_gtn_config(self.guild_id)
        embed = build_config_embed(interaction.guild, config)
        await self.parent_view.message.edit(embed=embed)
        await interaction.response.send_message(f"✅ Updated **{self.setting_key.replace('_', ' ').title()}** to {selected_role.mention}", ephemeral=True)

    @discord.ui.button(label="Clear Setting", style=discord.ButtonStyle.danger)
    async def clear_role(self, interaction: discord.Interaction, button: discord.ui.Button):
        await update_gtn_config(self.guild_id, {f"{self.setting_key}_id": None})
        
        config = await get_gtn_config(self.guild_id)
        embed = build_config_embed(interaction.guild, config)
        await self.parent_view.message.edit(embed=embed)
        await interaction.response.send_message(f"🗑️ Cleared **{self.setting_key.replace('_', ' ').title()}**", ephemeral=True)


class ChannelPickerView(discord.ui.View):
    def __init__(self, guild_id: str, parent_view: discord.ui.View):
        super().__init__(timeout=600.0)
        self.guild_id = guild_id
        self.parent_view = parent_view

    @discord.ui.select(cls=discord.ui.ChannelSelect, placeholder="Choose a channel...", channel_types=[discord.ChannelType.text])
    async def select_channel(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        selected_channel = select.values[0]
        await update_gtn_config(self.guild_id, {"log_channel_id": selected_channel.id})
        
        config = await get_gtn_config(self.guild_id)
        embed = build_config_embed(interaction.guild, config)
        await self.parent_view.message.edit(embed=embed)
        await interaction.response.send_message(f"✅ Updated **Log Channel** to {selected_channel.mention}", ephemeral=True)

    @discord.ui.button(label="Clear Setting", style=discord.ButtonStyle.danger)
    async def clear_channel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await update_gtn_config(self.guild_id, {"log_channel_id": None})
        
        config = await get_gtn_config(self.guild_id)
        embed = build_config_embed(interaction.guild, config)
        await self.parent_view.message.edit(embed=embed)
        await interaction.response.send_message("🗑️ Cleared **Log Channel**", ephemeral=True)


class GTNConfigView(discord.ui.View):
    def __init__(self, guild_id: str):
        super().__init__(timeout=600.0)  # 10 minutes timeout
        self.guild_id = guild_id
        self.message = None
        self.add_item(SettingSelect())

    @discord.ui.button(label="Preview", style=discord.ButtonStyle.secondary, emoji="👁️", row=1)
    async def preview_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        """Ephemeral preview of every message the game sends, using the saved settings."""
        config = await get_gtn_config(self.guild_id)
        user = interaction.user
        start = build_start_embed(1, 100, "Sample Prize")
        win = build_win_embed(user, 42, 17)
        embeds = [
            discord.Embed(title="👁️ Preview", description="Messages the game sends with your current settings.\n*Preview only — no game was started.*", color=DARK_BLUE),
            start, win,
        ]
        if config.get("dm_winners", True):
            embeds.append(build_dm_embed(user, 42, 17, interaction.guild.name))
        else:
            embeds.append(discord.Embed(description="✉️ Winner DMs are **disabled**, so no DM is sent.", color=DARK_BLUE))
        log_chan = interaction.guild.get_channel(config["log_channel_id"]) if config.get("log_channel_id") else None
        if log_chan:
            embeds.append(build_log_embed(user, user.id, 42, 17, 95, log_chan))
        else:
            embeds.append(discord.Embed(description="📺 No log channel set, so no game log is posted.", color=DARK_BLUE))
        await interaction.response.send_message(embeds=embeds, ephemeral=True)

    async def on_timeout(self):
        await self.disable_panel()

    async def disable_panel(self):
        for item in self.children:
            item.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except Exception:
                pass


# ------------------ GTN COG ------------------ #
class GuessTheNumber(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def cog_load(self):
        self.expire_games.start()

    async def cog_unload(self):
        self.expire_games.cancel()

    # ------------------ AUTO-END (1 DAY, NO WINNER) ------------------ #
    @tasks.loop(minutes=5)
    async def expire_games(self):
        """Ends every game that has been running for 1 day without a correct guess: the game is deleted
        from MongoDB, a message is posted in the game channel and the log channel gets a log (if set)."""
        now = datetime.now(timezone.utc)
        try:
            games = await gtn_games_col.find({}).to_list(length=None)
        except Exception as e:
            print(f"[gtn] couldn't check for expired games: {e!r}")
            return

        for game in games:
            try:
                start_dt = datetime.fromisoformat(game["start_time"])
            except (KeyError, ValueError):
                continue
            if start_dt.tzinfo is None:
                start_dt = start_dt.replace(tzinfo=timezone.utc)
            if now - start_dt < GAME_MAX_AGE:
                continue

            # delete first: if anything below fails, the game is still gone and can't be "ended" twice
            await delete_active_game(game["channel_id"])
            await self._announce_auto_end(game, int((now - start_dt).total_seconds()))

    @expire_games.before_loop
    async def _before_expire_games(self):
        await self.bot.wait_until_ready()

    async def _announce_auto_end(self, game: dict, duration_sec: int):
        guild = self.bot.get_guild(int(game["guild_id"]))
        if not guild:
            return
        guesses = game.get("guesses_count", 0)
        channel = guild.get_channel(game["channel_id"])

        if channel:
            reason = "nobody played" if guesses == 0 else "nobody guessed the number"
            try:
                await channel.send(embed=discord.Embed(
                    title="⌛ Game Ended Automatically",
                    description=f"This game ran for 1 day and {reason}.\n"
                                f"The number was **{game['target']}** ({guesses} guesses were made).",
                    color=DARK_BLUE))
            except discord.HTTPException:
                pass

        config = await gtn_config_col.find_one({"guild_id": str(guild.id)}) or {}
        log_chan = guild.get_channel(config["log_channel_id"]) if config.get("log_channel_id") else None
        if log_chan:
            log = discord.Embed(title="📊 Guess The Number - Game Auto-Ended", color=DARK_BLUE, timestamp=datetime.now(timezone.utc))
            log.add_field(name="Reason", value="No winner after 1 day", inline=True)
            log.add_field(name="Started By", value=f"<@{game['starter_id']}>", inline=True)
            log.add_field(name="Target Number", value=str(game["target"]), inline=True)
            log.add_field(name="Total Guesses", value=str(guesses), inline=True)
            log.add_field(name="Duration", value=f"{duration_sec}s", inline=True)
            log.add_field(name="Channel", value=channel.mention if channel else f"<#{game['channel_id']}>", inline=True)
            try:
                await log_chan.send(embed=log)
            except discord.HTTPException:
                pass

    async def send_missing_args(self, ctx, usage: str):
        embed = discord.Embed(
            title="⚠️ Missing Arguments",
            description=f"Usage: `{usage}`",
            color=discord.Color.gold()
        )
        await ctx.send(embed=embed, ephemeral=True)

    # ------------------ CONFIG COMMAND ------------------ #
    @commands.hybrid_command(
        name="guessthenumberconfig",
        aliases=["gtnconfig"],
        description="Configure Guess The Number settings for this server."
    )
    @commands.has_permissions(administrator=True)
    async def gtn_config(self, ctx):
        guild_id = str(ctx.guild.id)

        # Disable buttons on previous config message if executed within 10 minutes
        if guild_id in active_config_messages:
            old_msg, old_view = active_config_messages[guild_id]
            await old_view.disable_panel()

        config = await get_gtn_config(guild_id)
        embed = build_config_embed(ctx.guild, config)
        view = GTNConfigView(guild_id)

        msg = await ctx.send(embed=embed, view=view)
        view.message = msg
        active_config_messages[guild_id] = (msg, view)

    # ------------------ GTN START COMMAND ------------------ #
    @commands.hybrid_group(
        name="guessthenumber",
        aliases=["gtn"], 
        description="Start a Guess The Number game (or use `?gtn end` to stop one).",
        usage="?gtn {min} {max} {channel} {prize}",
        invoke_without_command=True,
        fallback="start",
        extras={"admin": True}
    )
    @app_commands.describe(
        min_val="Minimum number",
        max_val="Maximum number",
        channel="Target channel for the game",
        prize="Prize for winning"
    )
    async def gtn_start(
        self,
        ctx,
        min_val: int,
        max_val: int,
        channel: discord.TextChannel,
        *,
        prize: str
    ):
        if min_val is None or max_val is None or channel is None or not prize:
            return await self.send_missing_args(ctx, "?gtn {min} {max} {channel} {prize}")

        if min_val >= max_val:
            return await ctx.send(embed=discord.Embed(description="❌ Minimum value must be strictly smaller than maximum value.", color=discord.Color.red()), ephemeral=True)

        config = await get_gtn_config(str(ctx.guild.id))

        denied = self._permission_error(ctx, config, "start")
        if denied:
            return await ctx.send(embed=discord.Embed(description=denied, color=discord.Color.red()), ephemeral=True)

        # Check for existing game in channel
        existing = await get_active_game(channel.id)
        if existing:
            return await ctx.send(embed=discord.Embed(description=f"❌ An active game is already running in {channel.mention}!", color=discord.Color.red()), ephemeral=True)

        target_number = random.randint(min_val, max_val)

        # Post message in the target channel
        game_msg = await channel.send(embed=build_start_embed(min_val, max_val, prize))

        # Save active game state
        game_data = {
            "guild_id": str(ctx.guild.id),
            "channel_id": channel.id,
            "starter_id": ctx.author.id,
            "target": target_number,
            "min": min_val,
            "max": max_val,
            "prize": prize,
            "guesses_count": 0,
            "start_time": datetime.now(timezone.utc).isoformat(),
            "message_id": game_msg.id
        }
        await save_active_game(game_data)

        # Direct message to game starter
        dm_ok = True
        try:
            await ctx.author.send(embed=discord.Embed(
                title="✅ Game Started",
                description=f"Random answer ||**{target_number}**|| has been set. Start guessing here: {channel.mention}",
                color=discord.Color.green()))
        except (discord.Forbidden, discord.HTTPException):
            dm_ok = False

        # Confirmation in the channel where the command was used (even when the game runs in another channel)
        note = "" if dm_ok else "\n⚠️ I couldn't DM you the answer. Please enable DMs from server members."
        await ctx.send(embed=discord.Embed(
            title="✅ Game Started",
            description=f"The game was successfully started in {channel.mention}.\n"
                        f"Range: **{min_val}** – **{max_val}** • Prize: **{prize}**{note}",
            color=discord.Color.green()))

    # ------------------ GTN END COMMAND ------------------ #
    @gtn_start.command(
        name="end",
        aliases=["stop", "cancel"],
        description="End the running Guess The Number game in a channel.",
        usage="?gtn end [channel]"
    )
    @app_commands.describe(channel="Channel whose game should end (defaults to the current channel)")
    async def gtn_end(self, ctx, channel: discord.TextChannel = None):
        channel = channel or ctx.channel
        config = await get_gtn_config(str(ctx.guild.id))

        denied = self._permission_error(ctx, config, "end")
        if denied:
            return await ctx.send(embed=discord.Embed(description=denied, color=discord.Color.red()), ephemeral=True)

        game = await get_active_game(channel.id)
        if not game:
            return await ctx.send(embed=discord.Embed(
                description=f"❌ There is no active game in {channel.mention}.", color=discord.Color.red()), ephemeral=True)

        await delete_active_game(channel.id)

        ended = discord.Embed(
            title="🛑 Game Ended",
            description=f"This game was ended by {ctx.author.mention}.\nThe number was **{game['target']}** "
                        f"({game.get('guesses_count', 0)} guesses were made).",
            color=DARK_BLUE)
        try:
            await channel.send(embed=ended)
        except discord.HTTPException:
            pass

        # Confirmation in the command channel (also covers ending a game that runs in another channel)
        if channel.id != ctx.channel.id or ctx.interaction:
            await ctx.send(embed=discord.Embed(
                description=f"✅ The game in {channel.mention} has been ended.", color=discord.Color.green()))

        log_chan = ctx.guild.get_channel(config["log_channel_id"]) if config.get("log_channel_id") else None
        if log_chan:
            log = discord.Embed(title="📊 Guess The Number - Game Cancelled", color=DARK_BLUE, timestamp=datetime.now(timezone.utc))
            log.add_field(name="Ended By", value=ctx.author.mention, inline=True)
            log.add_field(name="Started By", value=f"<@{game['starter_id']}>", inline=True)
            log.add_field(name="Target Number", value=str(game["target"]), inline=True)
            log.add_field(name="Total Guesses", value=str(game.get("guesses_count", 0)), inline=True)
            log.add_field(name="Channel", value=channel.mention, inline=True)
            try:
                await log_chan.send(embed=log)
            except discord.HTTPException:
                pass

    def _permission_error(self, ctx, config: dict, action: str):
        """Same rule for starting and ending: Manager Role if one is set, else Manage Channels."""
        manager_role_id = config.get("manager_role_id")
        perms = ctx.author.guild_permissions
        if manager_role_id:
            if not any(r.id == manager_role_id for r in ctx.author.roles) and not perms.administrator:
                return f"❌ You lack the required Manager Role to {action} a game."
        elif not perms.manage_channels and not perms.administrator:
            return f"❌ You need the `Manage Channels` permission to {action} a game."
        return None

    # ------------------ GUESS LISTENER ------------------ #
    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or not message.guild:
            return

        # Check if message is a valid integer guess
        try:
            guess = int(message.content.strip())
        except ValueError:
            return

        game = await get_active_game(message.channel.id)
        if not game:
            return

        config = await get_gtn_config(str(message.guild.id))

        # 4. Required Role check: ignore guess silently if user lacks role
        req_role_id = config.get("required_role_id")
        if req_role_id:
            has_req = any(r.id == req_role_id for r in message.author.roles)
            if not has_req:
                return

        # Increment total guess count
        game["guesses_count"] += 1
        await save_active_game(game)

        # Correct Guess Logic
        if guess == game["target"]:
            await delete_active_game(message.channel.id)

            # 3. Add Win Role if configured
            win_role_id = config.get("win_role_id")
            if win_role_id:
                win_role = message.guild.get_role(win_role_id)
                if win_role:
                    try:
                        await message.author.add_roles(win_role)
                    except Exception:
                        pass

            # 2. Lock Channel for Lock Role if configured
            lock_role_id = config.get("lock_role_id")
            if lock_role_id:
                lock_role = message.guild.get_role(lock_role_id)
                if lock_role:
                    try:
                        overwrites = message.channel.overwrites_for(lock_role)
                        overwrites.send_messages = False
                        await message.channel.set_permissions(lock_role, overwrite=overwrites)
                    except Exception:
                        pass

            # Channel Victory Announcement
            await message.channel.send(
                content=f"🎉 Congratulations {message.author.mention}!",   # the ONLY mention (it pings once)
                embed=build_win_embed(message.author, game["target"], game["guesses_count"])
            )

            # 6. DM to Winners (if enabled) with jump button
            if config.get("dm_winners", True):
                dm_view = discord.ui.View()
                dm_view.add_item(discord.ui.Button(label="Message", url=message.jump_url, style=discord.ButtonStyle.link))

                try:
                    await message.author.send(
                        embed=build_dm_embed(message.author, game["target"], game["guesses_count"], message.guild.name),
                        view=dm_view
                    )
                except discord.Forbidden:
                    pass

            # 5. Send Log to Log Channel
            log_chan_id = config.get("log_channel_id")
            if log_chan_id:
                log_chan = message.guild.get_channel(log_chan_id)
                if log_chan:
                    start_dt = datetime.fromisoformat(game["start_time"])
                    duration_sec = int((datetime.now(timezone.utc) - start_dt).total_seconds())

                    await log_chan.send(embed=build_log_embed(
                        message.author, game["starter_id"], game["target"],
                        game["guesses_count"], duration_sec, message.channel))


async def setup(bot):
    await bot.add_cog(GuessTheNumber(bot))